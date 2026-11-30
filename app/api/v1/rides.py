import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, status as http_status
from sqlalchemy.orm import Session

from app.api.deps import (
    get_current_user,
    get_db,
    get_distance_provider,
    get_fare_config,
    get_matching_config,
    require_roles,
)
from app.db.models.ride import RideStatus
from app.db.models.user import Role, User
from app.schemas.common import Page
from app.schemas.offer import OfferDecisionResponse
from app.schemas.ride import (
    CancelRequest,
    CancelResponse,
    FareBreakdownOut,
    RideCreate,
    RideEstimateRequest,
    RideEventResponse,
    RideResponse,
    ride_to_response,
)
from app.services import matching_service, ride_service
from app.services.distance import DistanceProvider
from app.services.fare_service import FareConfig
from app.services.matching_service import MatchingConfig

router = APIRouter(prefix="/rides", tags=["rides"])

rider_only = require_roles(Role.RIDER)
driver_only = require_roles(Role.DRIVER)
rider_or_driver = require_roles(Role.RIDER, Role.DRIVER)

IdempotencyKey = Annotated[
    str,
    Header(
        pattern=r"^[A-Za-z0-9_-]{8,128}$",
        description="Unique key (8-128 chars: letters, digits, _ -) so retries never double-book.",
    ),
]


@router.post("/estimate", response_model=FareBreakdownOut)
def estimate_fare(
    payload: RideEstimateRequest,
    _user: User = Depends(rider_only),
    provider: DistanceProvider = Depends(get_distance_provider),
    config: FareConfig = Depends(get_fare_config),
) -> FareBreakdownOut:
    breakdown = ride_service.estimate_ride(payload, provider, config)
    return FareBreakdownOut.model_validate(breakdown.to_dict())


@router.post("", response_model=RideResponse, status_code=http_status.HTTP_201_CREATED)
def create_ride(
    payload: RideCreate,
    response: Response,
    idempotency_key: IdempotencyKey,
    db: Session = Depends(get_db),
    user: User = Depends(rider_only),
    provider: DistanceProvider = Depends(get_distance_provider),
    config: FareConfig = Depends(get_fare_config),
    matching: MatchingConfig = Depends(get_matching_config),
) -> RideResponse:
    ride, created = ride_service.create_ride(db, user, payload, idempotency_key, provider, config)
    body = ride_to_response(ride)  # built BEFORE dispatch, which commits/rolls back freely
    if created:
        # Booking is already committed; finding a driver is best-effort and retried by the tick.
        matching_service.dispatch_quietly(db, ride.id, matching)
    else:  # replay of an earlier identical request
        response.status_code = http_status.HTTP_200_OK
        response.headers["Idempotent-Replay"] = "true"
    return body


@router.get("", response_model=Page[RideResponse])
def list_my_rides(
    ride_status: RideStatus | None = Query(default=None, alias="status"),
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    user: User = Depends(rider_or_driver),
) -> dict:
    rides, total = ride_service.list_rides(
        db, user, status=ride_status, created_from=created_from, created_to=created_to,
        page=page, page_size=page_size,
    )
    return {
        "items": [ride_to_response(r) for r in rides],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/{ride_id}", response_model=RideResponse)
def read_ride(
    ride_id: uuid.UUID, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> RideResponse:
    return ride_to_response(ride_service.get_ride_for_user(db, user, ride_id))


@router.get("/{ride_id}/events", response_model=list[RideEventResponse])
def read_ride_events(
    ride_id: uuid.UUID, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> list:
    return ride_service.list_events(db, user, ride_id)


@router.post("/{ride_id}/accept", response_model=RideResponse)
def accept_ride(
    ride_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(driver_only),
    matching: MatchingConfig = Depends(get_matching_config),
) -> RideResponse:
    """Accept the ride currently offered to you. Idempotent for the same driver."""
    return ride_to_response(matching_service.accept_offer(db, user, ride_id, matching))


@router.post("/{ride_id}/reject", response_model=OfferDecisionResponse)
def reject_ride(
    ride_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(driver_only),
    matching: MatchingConfig = Depends(get_matching_config),
) -> OfferDecisionResponse:
    """Decline the ride currently offered to you; it moves on to the next driver."""
    decision = matching_service.reject_offer(db, user, ride_id, matching)
    return OfferDecisionResponse(ride_id=decision.ride_id, status=decision.status)


@router.post("/{ride_id}/arrive", response_model=RideResponse)
def mark_arrived(
    ride_id: uuid.UUID, db: Session = Depends(get_db), user: User = Depends(driver_only)
) -> RideResponse:
    return ride_to_response(ride_service.arrive(db, user, ride_id))


@router.post("/{ride_id}/start", response_model=RideResponse)
def start_ride(
    ride_id: uuid.UUID, db: Session = Depends(get_db), user: User = Depends(driver_only)
) -> RideResponse:
    return ride_to_response(ride_service.start(db, user, ride_id))


@router.post("/{ride_id}/complete", response_model=RideResponse)
def complete_ride(
    ride_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(driver_only),
    config: FareConfig = Depends(get_fare_config),
) -> RideResponse:
    return ride_to_response(ride_service.complete(db, user, ride_id, config))


@router.post("/{ride_id}/cancel", response_model=CancelResponse)
def cancel_ride(
    ride_id: uuid.UUID,
    payload: CancelRequest | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(rider_or_driver),
    config: FareConfig = Depends(get_fare_config),
    matching: MatchingConfig = Depends(get_matching_config),
) -> CancelResponse:
    """Rider: cancels the ride (fee once a driver is assigned).
    Driver: releases the ride back to the queue, and it is re-offered to other drivers."""
    ride = ride_service.cancel_ride(
        db, user, ride_id, payload.reason if payload else None, config
    )
    body = CancelResponse(
        ride_id=ride.id,
        status=RideStatus(ride.status),
        cancelled_by=ride.cancelled_by,
        cancellation_fee=ride.cancellation_fee,
    )
    if user.role == Role.DRIVER.value:
        matching_service.dispatch_quietly(db, ride_id, matching)
    return body