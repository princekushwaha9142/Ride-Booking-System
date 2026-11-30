
import math
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from app.db.models.ride_event import INTERNAL_EVENT_TYPES, EventType, RideEvent

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.clock import utcnow
from app.core.config import get_settings
from app.core.exceptions import (
    ConflictError,
    IdempotencyKeyReuseError,
    NotFoundError,
    UnprocessableError,
)
from app.db.models.driver_profile import DriverProfile
from app.db.models.ride import Ride, RideStatus
from app.db.models.ride_event import EventType, RideEvent
from app.db.models.ride_offer import OfferStatus, RideOffer
from app.db.models.user import Role, User
from app.db.utils import violated_constraint
from app.schemas.ride import RideCreate, RideEstimateRequest
from app.services import idempotency
from app.services.distance import DistanceProvider, Route
from app.services.fare_service import FareBreakdown, FareConfig, calculate_fare, money
from app.services.ride_state import Actor, ensure_transition

CREATE_ENDPOINT = "POST /api/v1/rides"


# --- Loading helpers ------------------------------------------------------------
def _ride_options():
    """Eager-load everything a response needs, so listing N rides costs a fixed
    number of queries (no N+1)."""
    return (
        joinedload(Ride.rider),
        joinedload(Ride.driver).joinedload(DriverProfile.user),
        joinedload(Ride.driver).selectinload(DriverProfile.vehicles),
    )


def _load_ride(db: Session, ride_id: uuid.UUID, *, fresh: bool = False) -> Ride | None:
    stmt = select(Ride).where(Ride.id == ride_id).options(*_ride_options())
    if fresh:
        stmt = stmt.execution_options(populate_existing=True)
    return db.execute(stmt).scalar_one_or_none()


def _reload(db: Session, ride_id: uuid.UUID) -> Ride:
    ride = _load_ride(db, ride_id, fresh=True)
    assert ride is not None
    return ride


def _lock_ride(db: Session, ride_id: uuid.UUID, *ownership) -> Ride:
    """SELECT ... FOR UPDATE with the ownership test INSIDE the query, so someone who
    doesn't own the ride never even takes its lock. No match = 404 (don't reveal existence)."""
    ride = db.execute(
        select(Ride).where(Ride.id == ride_id, *ownership).with_for_update()
    ).scalar_one_or_none()
    if ride is None:
        raise NotFoundError("Ride not found")
    return ride


def _driver_profile_id(db: Session, user: User) -> uuid.UUID:
    profile_id = db.execute(
        select(DriverProfile.id).where(DriverProfile.user_id == user.id)
    ).scalar_one_or_none()
    if profile_id is None:
        raise NotFoundError("Ride not found")
    return profile_id


def _as_utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)  # naive input is treated as UTC
    return value


# --- Quote / create -------------------------------------------------------------
def _quote(
    payload: RideEstimateRequest, provider: DistanceProvider, config: FareConfig
) -> tuple[Route, FareBreakdown]:
    route = provider.route(
        (payload.pickup.latitude, payload.pickup.longitude),
        (payload.destination.latitude, payload.destination.longitude),
    )
    settings = get_settings()
    if route.distance_km < settings.ride_min_distance_km:
        raise UnprocessableError("Pickup and destination are too close together")
    if route.distance_km > settings.ride_max_distance_km:
        raise UnprocessableError(
            f"Trips longer than {settings.ride_max_distance_km} km are not supported"
        )
    breakdown = calculate_fare(
        route.distance_km, route.duration_min, config,
        is_estimate=True, distance_source=route.source,
    )
    return route, breakdown


def estimate_ride(
    payload: RideEstimateRequest, provider: DistanceProvider, config: FareConfig
) -> FareBreakdown:
    return _quote(payload, provider, config)[1]


def create_ride(
    db: Session,
    rider: User,
    payload: RideCreate,
    idempotency_key: str,
    provider: DistanceProvider,
    config: FareConfig,
) -> tuple[Ride, bool]:
    """Returns (ride, created). created=False means this was a replay of an earlier request."""
    route, breakdown = _quote(payload, provider, config)  # no DB writes yet
    request_hash = idempotency.fingerprint(payload)

    record_id, existing = idempotency.claim(
        db, user_id=rider.id, endpoint=CREATE_ENDPOINT,
        key=idempotency_key, request_hash=request_hash,
    )
    if existing is not None:
        if existing.request_hash != request_hash:
            raise IdempotencyKeyReuseError()
        if existing.resource_id is None:
            raise ConflictError("A request with this Idempotency-Key is still being processed")
        db.rollback()  # nothing to write; release the transaction
        return _reload(db, existing.resource_id), False

    ride = Ride(
        id=uuid.uuid4(),
        rider_id=rider.id,
        pickup_lat=Decimal(str(payload.pickup.latitude)),
        pickup_lng=Decimal(str(payload.pickup.longitude)),
        pickup_address=payload.pickup.address,
        dest_lat=Decimal(str(payload.destination.latitude)),
        dest_lng=Decimal(str(payload.destination.longitude)),
        dest_address=payload.destination.address,
        distance_km=route.distance_km,
        estimated_duration_min=route.duration_min,
        currency=config.currency,
        estimated_fare=breakdown.total,
        fare_snapshot=breakdown.to_dict(),
    )
    try:
        db.add(ride)
        db.flush()  # the INSERT is sent here, so a constraint violation can raise HERE
        db.add(
            RideEvent(
                ride_id=ride.id,
                event_type=EventType.RIDE_REQUESTED.value,
                from_status=None,
                to_status=RideStatus.REQUESTED.value,
                actor_id=rider.id,
                actor_role=Actor.RIDER.value,
                details={
                    "estimated_fare": format(breakdown.total, "f"),
                    "distance_km": format(route.distance_km, "f"),
                },
            )
        )
        idempotency.attach_resource(db, record_id, ride.id)
        db.commit()  # ride + event + idempotency record: all or nothing
    except IntegrityError as exc:
        db.rollback()  # also undoes the idempotency claim, so a later retry can succeed
        if violated_constraint(exc) == "uq_rides_one_active_per_rider":
            raise ConflictError("You already have an active ride") from exc
        raise
    return _reload(db, ride.id), True


# --- Reading --------------------------------------------------------------------
def get_ride_for_user(db: Session, user: User, ride_id: uuid.UUID) -> Ride:
    """Rider who owns it, the driver assigned to it, or an admin. Everyone else: 404."""
    ride = _load_ride(db, ride_id)
    if ride is None:
        raise NotFoundError("Ride not found")
    if user.role == Role.ADMIN.value:
        return ride
    if user.role == Role.RIDER.value and ride.rider_id == user.id:
        return ride
    if user.role == Role.DRIVER.value and ride.driver is not None and ride.driver.user_id == user.id:
        return ride
    raise NotFoundError("Ride not found")


def list_events(db: Session, user: User, ride_id: uuid.UUID) -> list[RideEvent]:
    ride = get_ride_for_user(db, user, ride_id)  # same visibility rules as the ride itself
    stmt = select(RideEvent).where(RideEvent.ride_id == ride.id)
    if user.role != Role.ADMIN.value:
        # Offer-level events (who was asked, who declined) are internal operational data.
        stmt = stmt.where(RideEvent.event_type.not_in(INTERNAL_EVENT_TYPES))
    return list(db.execute(stmt.order_by(RideEvent.id)).scalars())


def get_active_ride_for_driver(db: Session, user: User) -> Ride:
    active_ride_id = db.execute(
        select(DriverProfile.active_ride_id).where(DriverProfile.user_id == user.id)
    ).scalar_one_or_none()
    ride = _load_ride(db, active_ride_id) if active_ride_id else None
    if ride is None:
        raise NotFoundError("No active ride")
    return ride


def list_rides(
    db: Session,
    user: User,
    *,
    status: RideStatus | None,
    created_from: datetime | None,
    created_to: datetime | None,
    page: int,
    page_size: int,
) -> tuple[list[Ride], int]:
    created_from, created_to = _as_utc(created_from), _as_utc(created_to)
    if created_from and created_to and created_from > created_to:
        raise UnprocessableError("created_from must not be after created_to")

    if user.role == Role.RIDER.value:
        filters = [Ride.rider_id == user.id]
    else:  # DRIVER (the route guard excludes everyone else)
        profile_id = db.execute(
            select(DriverProfile.id).where(DriverProfile.user_id == user.id)
        ).scalar_one_or_none()
        if profile_id is None:
            return [], 0
        filters = [Ride.driver_id == profile_id]

    if status is not None:
        filters.append(Ride.status == status.value)
    if created_from is not None:
        filters.append(Ride.created_at >= created_from)
    if created_to is not None:
        filters.append(Ride.created_at <= created_to)

    total = db.execute(select(func.count()).select_from(Ride).where(*filters)).scalar_one()
    items = (
        db.execute(
            select(Ride)
            .where(*filters)
            .options(*_ride_options())
            .order_by(Ride.created_at.desc(), Ride.id.desc())  # id breaks ties => stable pages
            .limit(page_size)
            .offset((page - 1) * page_size)
        )
        .scalars()
        .all()
    )
    return list(items), total


# --- Transitions ----------------------------------------------------------------
def _transition(
    db: Session,
    ride: Ride,
    target: RideStatus,
    actor: Actor,
    actor_id: uuid.UUID,
    event_type: EventType,
    details: dict | None = None,
) -> None:
    current = RideStatus(ride.status)
    ensure_transition(current, target, actor)  # raises 409 / 403 if not allowed
    ride.status = target.value
    db.add(
        RideEvent(
            ride_id=ride.id,
            event_type=event_type.value,
            from_status=current.value,
            to_status=target.value,
            actor_id=actor_id,
            actor_role=actor.value,
            details=details or {},
        )
    )


def _free_driver(db: Session, driver_id: uuid.UUID | None, ride_id: uuid.UUID) -> None:
    
    if driver_id is not None:
        db.execute(
            update(DriverProfile)
            .where(DriverProfile.id == driver_id, DriverProfile.active_ride_id == ride_id)
            .values(active_ride_id=None)
        )


def _noop(db: Session, ride_id: uuid.UUID) -> Ride:
    
    db.rollback()  # release the row lock
    return _reload(db, ride_id)


def arrive(db: Session, user: User, ride_id: uuid.UUID) -> Ride:
    ride = _lock_ride(db, ride_id, Ride.driver_id == _driver_profile_id(db, user))
    if ride.status == RideStatus.ARRIVED.value:
        return _noop(db, ride_id)
    _transition(db, ride, RideStatus.ARRIVED, Actor.DRIVER, user.id, EventType.DRIVER_ARRIVED)
    ride.arrived_at = utcnow()
    db.commit()
    return _reload(db, ride_id)


def start(db: Session, user: User, ride_id: uuid.UUID) -> Ride:
    ride = _lock_ride(db, ride_id, Ride.driver_id == _driver_profile_id(db, user))
    if ride.status == RideStatus.IN_PROGRESS.value:
        return _noop(db, ride_id)
    _transition(db, ride, RideStatus.IN_PROGRESS, Actor.DRIVER, user.id, EventType.RIDE_STARTED)
    ride.started_at = utcnow()
    db.commit()
    return _reload(db, ride_id)


def complete(db: Session, user: User, ride_id: uuid.UUID, config: FareConfig) -> Ride:
    ride = _lock_ride(db, ride_id, Ride.driver_id == _driver_profile_id(db, user))
    if ride.status == RideStatus.COMPLETED.value:
        return _noop(db, ride_id)
    _transition(db, ride, RideStatus.COMPLETED, Actor.DRIVER, user.id, EventType.RIDE_COMPLETED)

    now = utcnow()
    # Distance is the ESTIMATED straight-line distance until real trip tracking exists;
    # only the duration is measured. Clients can't supply either number.
    minutes = max(1, math.ceil((now - ride.started_at).total_seconds() / 60))
    breakdown = calculate_fare(
        ride.distance_km, minutes, config,
        is_estimate=False, distance_source=ride.fare_snapshot["distance_source"],
    )
    ride.completed_at = now
    ride.final_fare = breakdown.total
    ride.final_fare_snapshot = breakdown.to_dict()
    _free_driver(db, ride.driver_id, ride.id)
    db.commit()
    return _reload(db, ride_id)


def cancel_ride(
    db: Session, user: User, ride_id: uuid.UUID, reason: str | None, config: FareConfig
) -> Ride:
    if user.role == Role.RIDER.value:
        return _rider_cancel(db, user, ride_id, reason, config)
    return _driver_release(db, user, ride_id, reason)


def _rider_cancel(
    db: Session, user: User, ride_id: uuid.UUID, reason: str | None, config: FareConfig
) -> Ride:
    ride = _lock_ride(db, ride_id, Ride.rider_id == user.id)
    if ride.status == RideStatus.CANCELLED.value:
        return _noop(db, ride_id)

    prior = RideStatus(ride.status)
    _transition(
        db, ride, RideStatus.CANCELLED, Actor.RIDER, user.id,
        EventType.RIDE_CANCELLED_BY_RIDER, {"reason": reason},
    )
    # The fee applies once a driver has been committed to this ride.
    fee_applies = prior in (RideStatus.DRIVER_ASSIGNED, RideStatus.ARRIVED)
    now = utcnow()
    ride.cancellation_fee = config.cancellation_fee if fee_applies else money(Decimal("0"))
    ride.cancelled_by = Actor.RIDER.value
    ride.cancellation_reason = reason
    ride.cancelled_at = now
    # A driver who is still deciding must not be able to accept a cancelled ride.
    db.execute(
        update(RideOffer)
        .where(RideOffer.ride_id == ride.id, RideOffer.status == OfferStatus.OFFERED.value)
        .values(status=OfferStatus.CANCELLED.value, resolved_at=now)
        .execution_options(synchronize_session=False)
    )
    _free_driver(db, ride.driver_id, ride.id)
    db.commit()
    return _reload(db, ride_id)

def _driver_release(db: Session, user: User, ride_id: uuid.UUID, reason: str | None) -> Ride:
    profile_id = _driver_profile_id(db, user)
    ride = _lock_ride(db, ride_id, Ride.driver_id == profile_id)
    _transition(
        db, ride, RideStatus.REQUESTED, Actor.DRIVER, user.id,
        EventType.DRIVER_RELEASED, {"reason": reason},
    )
    # The ride goes back to the queue for re-matching; this driver is no longer attached.
    _free_driver(db, profile_id, ride.id)
    ride.driver_id = None
    ride.assigned_at = None
    ride.arrived_at = None
    db.commit()
    return _reload(db, ride_id)