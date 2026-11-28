import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.models.ride import Ride, RideStatus

from enum import Enum

from app.core.exceptions import ConflictError, ForbiddenError
from app.db.models.ride import RideStatus
class Actor(str, Enum):
    RIDER = "RIDER"
    DRIVER = "DRIVER"
    SYSTEM = "SYSTEM"  # background jobs / matching service


class InvalidTransitionError(ConflictError):
    code = "invalid_ride_transition"
    default_message = "Invalid ride status transition"


S = RideStatus
_ALLOWED: dict[tuple[RideStatus, RideStatus], frozenset[Actor]] = {
    (S.REQUESTED, S.DRIVER_ASSIGNED): frozenset({Actor.DRIVER}),   # accept (Phase 6)
    (S.DRIVER_ASSIGNED, S.ARRIVED): frozenset({Actor.DRIVER}),
    (S.ARRIVED, S.IN_PROGRESS): frozenset({Actor.DRIVER}),
    (S.IN_PROGRESS, S.COMPLETED): frozenset({Actor.DRIVER}),
    (S.REQUESTED, S.CANCELLED): frozenset({Actor.RIDER}),
    (S.DRIVER_ASSIGNED, S.CANCELLED): frozenset({Actor.RIDER}),
    (S.ARRIVED, S.CANCELLED): frozenset({Actor.RIDER}),
    # A driver who bails out RELEASES the ride back to the queue (re-match).
    (S.DRIVER_ASSIGNED, S.REQUESTED): frozenset({Actor.DRIVER}),
    (S.ARRIVED, S.REQUESTED): frozenset({Actor.DRIVER}),
    (S.REQUESTED, S.EXPIRED): frozenset({Actor.SYSTEM}),           # no driver found (Phase 6)
}


def ensure_transition(current: RideStatus, target: RideStatus, actor: Actor) -> None:
    """Raise unless `actor` may move a ride from `current` to `target`."""
    allowed_actors = _ALLOWED.get((current, target))
    if allowed_actors is None:
        raise InvalidTransitionError(
            f"Cannot move a ride from {current.value} to {target.value}"
        )
    if actor not in allowed_actors:
        raise ForbiddenError("This action is not allowed for your role")
# --- Requests ----------------------------------------------------------------
class LocationIn(BaseModel):
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    address: str | None = Field(default=None, max_length=255)

    @field_validator("latitude", "longitude")
    @classmethod
    def _round(cls, value: float) -> float:
        return round(value, 6)  # about 0.1 m; matches NUMERIC(9,6)

    @field_validator("address")
    @classmethod
    def _clean(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class RideEstimateRequest(BaseModel):
    pickup: LocationIn
    destination: LocationIn


class RideCreate(RideEstimateRequest):
    pass


class CancelRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=255)

    @field_validator("reason")
    @classmethod
    def _clean(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


# --- Responses ---------------------------------------------------------------
class FareBreakdownOut(BaseModel):
    currency: str
    distance_km: Decimal
    duration_min: int
    distance_source: str
    is_estimate: bool
    rates: dict[str, Decimal]
    base_fare: Decimal
    distance_charge: Decimal
    time_charge: Decimal
    subtotal: Decimal
    minimum_fare_applied: bool
    fare_before_tax: Decimal
    booking_fee: Decimal
    tax: Decimal
    total: Decimal


class Location(BaseModel):
    latitude: float
    longitude: float
    address: str | None


class PartySummary(BaseModel):
    id: uuid.UUID
    full_name: str


class VehicleSummary(BaseModel):
    registration_number: str
    make: str
    model: str
    color: str
    vehicle_type: str


class DriverSummary(PartySummary):
    vehicle: VehicleSummary | None


class RideResponse(BaseModel):
    id: uuid.UUID
    status: RideStatus
    rider: PartySummary
    driver: DriverSummary | None
    pickup: Location
    destination: Location
    distance_km: Decimal
    estimated_duration_min: int
    currency: str
    estimated_fare: Decimal
    estimated_fare_breakdown: FareBreakdownOut
    final_fare: Decimal | None
    final_fare_breakdown: FareBreakdownOut | None
    cancelled_by: str | None
    cancellation_reason: str | None
    cancellation_fee: Decimal
    requested_at: datetime
    assigned_at: datetime | None
    arrived_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    cancelled_at: datetime | None


class CancelResponse(BaseModel):
    ride_id: uuid.UUID
    status: RideStatus
    cancelled_by: str | None
    cancellation_fee: Decimal


class RideEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event_type: str
    from_status: str | None
    to_status: str | None
    actor_role: str
    details: dict[str, Any]
    created_at: datetime


def ride_to_response(ride: Ride) -> RideResponse:
    """Build the public view. Only names and vehicle info are shared between rider and
    driver: no emails, phone numbers, or license numbers."""
    driver = None
    if ride.driver is not None:
        vehicle = ride.driver.vehicle
        driver = DriverSummary(
            id=ride.driver.id,
            full_name=ride.driver.user.full_name,
            vehicle=(
                VehicleSummary(
                    registration_number=vehicle.registration_number,
                    make=vehicle.make,
                    model=vehicle.model,
                    color=vehicle.color,
                    vehicle_type=vehicle.vehicle_type,
                )
                if vehicle
                else None
            ),
        )
    return RideResponse(
        id=ride.id,
        status=RideStatus(ride.status),
        rider=PartySummary(id=ride.rider.id, full_name=ride.rider.full_name),
        driver=driver,
        pickup=Location(
            latitude=float(ride.pickup_lat), longitude=float(ride.pickup_lng),
            address=ride.pickup_address,
        ),
        destination=Location(
            latitude=float(ride.dest_lat), longitude=float(ride.dest_lng),
            address=ride.dest_address,
        ),
        distance_km=ride.distance_km,
        estimated_duration_min=ride.estimated_duration_min,
        currency=ride.currency,
        estimated_fare=ride.estimated_fare,
        estimated_fare_breakdown=FareBreakdownOut.model_validate(ride.fare_snapshot),
        final_fare=ride.final_fare,
        final_fare_breakdown=(
            FareBreakdownOut.model_validate(ride.final_fare_snapshot)
            if ride.final_fare_snapshot
            else None
        ),
        cancelled_by=ride.cancelled_by,
        cancellation_reason=ride.cancellation_reason,
        cancellation_fee=ride.cancellation_fee,
        requested_at=ride.requested_at,
        assigned_at=ride.assigned_at,
        arrived_at=ride.arrived_at,
        started_at=ride.started_at,
        completed_at=ride.completed_at,
        cancelled_at=ride.cancelled_at,
    )