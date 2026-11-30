import logging
import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import Float, cast, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import utcnow
from app.core.config import Settings
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.db.models.driver_profile import Availability, DriverProfile, VerificationStatus
from app.db.models.ride import Ride, RideStatus
from app.db.models.ride_event import EventType, RideEvent
from app.db.models.ride_offer import OfferStatus, RideOffer
from app.db.models.user import User
from app.db.models.vehicle import Vehicle
from app.db.utils import violated_constraint
from app.services.distance import EARTH_RADIUS_KM
from app.services.ride_service import _driver_profile_id, _noop, _reload
from app.services.ride_state import Actor, ensure_transition

logger = logging.getLogger(__name__)

CANDIDATES_PER_ATTEMPT = 5


class OfferUnavailableError(ConflictError):
    code = "offer_unavailable"
    default_message = "This offer is no longer available"


class OfferExpiredError(ConflictError):
    code = "offer_expired"
    default_message = "This offer has expired"


@dataclass(frozen=True)
class MatchingConfig:
    offer_ttl: timedelta
    request_timeout: timedelta
    radius_km: Decimal
    location_max_age: timedelta

    @classmethod
    def from_settings(cls, s: Settings) -> "MatchingConfig":
        return cls(
            offer_ttl=timedelta(seconds=s.offer_ttl_seconds),
            request_timeout=timedelta(seconds=s.ride_request_timeout_seconds),
            radius_km=s.match_radius_km,
            location_max_age=timedelta(seconds=s.location_max_age_seconds),
        )


@dataclass(frozen=True)
class Candidate:
    driver_id: uuid.UUID
    distance_km: Decimal


@dataclass(frozen=True)
class DispatchResult:
    outcome: str  # skipped | waiting | offered | stalled | expired
    offers_expired: int = 0


@dataclass(frozen=True)
class OfferDecision:
    ride_id: uuid.UUID
    status: str


@dataclass
class TickResult:
    rides_processed: int = 0
    offers_made: int = 0
    offers_expired: int = 0
    rides_expired: int = 0
    errors: int = 0


# --- Small locking helpers ---------------------------------------------------------
def _lock_ride(db: Session, ride_id: uuid.UUID) -> Ride | None:
    return db.execute(
        select(Ride)
        .where(Ride.id == ride_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _lock_offer(db: Session, ride_id: uuid.UUID, driver_id: uuid.UUID) -> RideOffer | None:
    return db.execute(
        select(RideOffer)
        .where(RideOffer.ride_id == ride_id, RideOffer.driver_id == driver_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _expire_offer(db: Session, offer: RideOffer, now: datetime) -> None:
    offer.status = OfferStatus.EXPIRED.value
    offer.resolved_at = now
    db.add(
        RideEvent(
            ride_id=offer.ride_id,
            event_type=EventType.OFFER_EXPIRED.value,
            actor_role=Actor.SYSTEM.value,
            details={"offer_id": str(offer.id), "driver_id": str(offer.driver_id)},
        )
    )


# --- Candidate search ---------------------------------------------------------------
def _distance_km_sql(lat: float, lng: float):
    """Haversine (straight-line) distance from (lat, lng) to a driver's last location,
    computed inside PostgreSQL so it can filter and sort in one pass."""
    d_lat = cast(DriverProfile.last_lat, Float)
    d_lng = cast(DriverProfile.last_lng, Float)
    half_dlat = func.sin(func.radians(d_lat - lat) / 2.0)
    half_dlng = func.sin(func.radians(d_lng - lng) / 2.0)
    a = (
        half_dlat * half_dlat
        + math.cos(math.radians(lat)) * func.cos(func.radians(d_lat)) * half_dlng * half_dlng
    )
    return 2.0 * EARTH_RADIUS_KM * func.asin(func.sqrt(func.least(1.0, a)))


def find_candidates(
    db: Session, ride: Ride, config: MatchingConfig, now: datetime, limit: int
) -> list[Candidate]:
    """Eligible = approved, online, has an active vehicle, location fresh and within the
    radius, not on a ride, no pending offer, and never offered THIS ride before.
    Nearest first; the driver id breaks ties so ordering is deterministic."""
    distance = _distance_km_sql(float(ride.pickup_lat), float(ride.pickup_lng))
    already_offered = select(RideOffer.driver_id).where(RideOffer.ride_id == ride.id)
    has_pending_offer = (
        select(RideOffer.id)
        .where(RideOffer.driver_id == DriverProfile.id, RideOffer.status == OfferStatus.OFFERED.value)
        .exists()
    )
    has_active_vehicle = (
        select(Vehicle.id)
        .where(Vehicle.driver_id == DriverProfile.id, Vehicle.is_active.is_(True))
        .exists()
    )
    rows = db.execute(
        select(DriverProfile.id, distance.label("distance_km"))
        .where(
            DriverProfile.availability == Availability.ONLINE.value,
            DriverProfile.verification_status == VerificationStatus.APPROVED.value,
            DriverProfile.active_ride_id.is_(None),
            DriverProfile.last_lat.is_not(None),
            DriverProfile.last_location_at >= now - config.location_max_age,
            DriverProfile.id.not_in(already_offered),
            ~has_pending_offer,
            has_active_vehicle,
            distance <= float(config.radius_km),
        )
        .order_by(distance, DriverProfile.id)
        .limit(limit)
    ).all()
    return [Candidate(driver_id=row.id, distance_km=Decimal(f"{row.distance_km:.2f}")) for row in rows]


# --- Dispatch -------------------------------------------------------------------------
def dispatch_ride(
    db: Session, ride_id: uuid.UUID, config: MatchingConfig, now: datetime | None = None
) -> DispatchResult:
    """Make sure a REQUESTED ride has a live offer (or give up on it). Safe to call at any
    time, from anywhere, any number of times: the ride row lock serializes callers."""
    now = now or utcnow()
    ride = _lock_ride(db, ride_id)
    if ride is None or ride.status != RideStatus.REQUESTED.value:
        db.rollback()
        return DispatchResult("skipped")

    # Expire a lapsed offer (we hold the ride lock, so nobody else can act on it).
    offers = (
        db.execute(
            select(RideOffer)
            .where(RideOffer.ride_id == ride.id, RideOffer.status == OfferStatus.OFFERED.value)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
    expired = 0
    for offer in offers:
        if offer.expires_at > now:
            db.rollback()
            return DispatchResult("waiting")  # a driver is still deciding
        _expire_offer(db, offer, now)
        expired += 1

    # Nobody found in time: the ride expires (the "no driver found" scenario).
    if now - ride.requested_at >= config.request_timeout:
        ensure_transition(RideStatus.REQUESTED, RideStatus.EXPIRED, Actor.SYSTEM)
        ride.status = RideStatus.EXPIRED.value
        db.add(
            RideEvent(
                ride_id=ride.id,
                event_type=EventType.RIDE_EXPIRED.value,
                from_status=RideStatus.REQUESTED.value,
                to_status=RideStatus.EXPIRED.value,
                actor_role=Actor.SYSTEM.value,
                details={"reason": "NO_DRIVER_FOUND"},
            )
        )
        db.commit()
        return DispatchResult("expired", expired)

    for candidate in find_candidates(db, ride, config, now, CANDIDATES_PER_ATTEMPT):
        offer = RideOffer(
            id=uuid.uuid4(),
            ride_id=ride.id,
            driver_id=candidate.driver_id,
            distance_to_pickup_km=candidate.distance_km,
            offered_at=now,
            expires_at=now + config.offer_ttl,
        )
        try:
            with db.begin_nested():  # SAVEPOINT: a failed insert must not poison the transaction
                db.add(offer)
                db.flush()
        except IntegrityError as exc:
            if violated_constraint(exc) == "uq_ride_offers_one_pending_per_driver":
                continue  # someone else offered this driver a moment ago: try the next one
            raise
        db.add(
            RideEvent(
                ride_id=ride.id,
                event_type=EventType.DRIVER_OFFERED.value,
                actor_role=Actor.SYSTEM.value,
                details={
                    "offer_id": str(offer.id),
                    "driver_id": str(candidate.driver_id),
                    "distance_to_pickup_km": format(candidate.distance_km, "f"),
                    "expires_at": offer.expires_at.isoformat(),
                },
            )
        )
        db.commit()
        return DispatchResult("offered", expired)

    db.commit()  # persists any expiry done above; the ride stays REQUESTED
    return DispatchResult("stalled", expired)


def dispatch_quietly(
    db: Session, ride_id: uuid.UUID, config: MatchingConfig, now: datetime | None = None
) -> DispatchResult | None:
    """Dispatch that never raises. Called AFTER the caller's own commit, so a matching
    failure can't undo a booking; the tick retries any ride left without an offer."""
    try:
        return dispatch_ride(db, ride_id, config, now)
    except Exception:
        db.rollback()
        logger.exception("dispatch failed ride_id=%s (the tick will retry)", ride_id)
        return None


def run_dispatch_tick(
    db: Session, config: MatchingConfig, now: datetime | None = None, batch_size: int = 100
) -> TickResult:
    """Housekeeping pass: (1) rides whose live offer has lapsed, (2) rides stuck in REQUESTED
    with no live offer (new, released, or a dispatch that failed). Phase 10 runs this on a schedule."""
    now = now or utcnow()
    lapsed = (
        db.execute(
            select(RideOffer.ride_id)
            .where(RideOffer.status == OfferStatus.OFFERED.value, RideOffer.expires_at <= now)
            .distinct()
            .limit(batch_size)
        )
        .scalars()
        .all()
    )
    has_live_offer = (
        select(RideOffer.id)
        .where(RideOffer.ride_id == Ride.id, RideOffer.status == OfferStatus.OFFERED.value)
        .exists()
    )
    stalled = (
        db.execute(
            select(Ride.id)
            .where(Ride.status == RideStatus.REQUESTED.value, ~has_live_offer)
            .order_by(Ride.requested_at)
            .limit(batch_size)
        )
        .scalars()
        .all()
    )
    db.rollback()  # end the read-only transaction before dispatching

    result = TickResult()
    for ride_id in dict.fromkeys([*lapsed, *stalled]):  # de-duplicated, order kept
        try:
            outcome = dispatch_ride(db, ride_id, config, now)
        except Exception:
            db.rollback()
            logger.exception("tick: dispatch failed ride_id=%s", ride_id)
            result.errors += 1
            continue
        result.rides_processed += 1
        result.offers_expired += outcome.offers_expired
        if outcome.outcome == "offered":
            result.offers_made += 1
        elif outcome.outcome == "expired":
            result.rides_expired += 1
    return result


# --- Driver actions ---------------------------------------------------------------------
def get_pending_offer(
    db: Session, user: User, now: datetime | None = None
) -> tuple[RideOffer, Ride]:
    now = now or utcnow()
    row = db.execute(
        select(RideOffer, Ride)
        .join(DriverProfile, DriverProfile.id == RideOffer.driver_id)
        .join(Ride, Ride.id == RideOffer.ride_id)
        .where(
            DriverProfile.user_id == user.id,
            RideOffer.status == OfferStatus.OFFERED.value,
            RideOffer.expires_at > now,
            Ride.status == RideStatus.REQUESTED.value,
        )
    ).first()
    if row is None:
        raise NotFoundError("No pending offer")
    return row[0], row[1]


def accept_offer(
    db: Session,
    user: User,
    ride_id: uuid.UUID,
    config: MatchingConfig,
    now: datetime | None = None,
) -> Ride:
    """Atomic assignment. Locks ride -> offer -> driver, validates everything under the
    locks, then flips ride, driver and offer in ONE transaction."""
    now = now or utcnow()
    profile_id = _driver_profile_id(db, user)

    ride = _lock_ride(db, ride_id)
    offer = _lock_offer(db, ride_id, profile_id) if ride is not None else None
    if ride is None or offer is None:
        raise NotFoundError("Ride not found")  # also hides rides never offered to this driver

    if offer.status == OfferStatus.ACCEPTED.value and ride.driver_id == profile_id:
        return _noop(db, ride_id)  # double-tap or retry: already yours
    if offer.status != OfferStatus.OFFERED.value:
        raise OfferUnavailableError()

    if offer.expires_at <= now:
        _expire_offer(db, offer, now)
        db.commit()
        dispatch_quietly(db, ride_id, config, now)  # move straight on to the next driver
        raise OfferExpiredError()

    if ride.status != RideStatus.REQUESTED.value:
        raise OfferUnavailableError()

    driver = db.execute(
        select(DriverProfile)
        .where(DriverProfile.id == profile_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    if driver.verification_status != VerificationStatus.APPROVED.value:
        raise ForbiddenError("Driver account is not approved yet")
    if driver.availability != Availability.ONLINE.value:
        raise ConflictError("Go online to accept rides")
    if driver.active_ride_id is not None:
        raise ConflictError("You already have an active ride")

    ensure_transition(RideStatus.REQUESTED, RideStatus.DRIVER_ASSIGNED, Actor.DRIVER)

    # Conditional updates: only succeed if the world is still exactly as we validated it.
    assigned = db.execute(
        update(Ride)
        .where(
            Ride.id == ride.id,
            Ride.status == RideStatus.REQUESTED.value,
            Ride.driver_id.is_(None),
        )
        .values(driver_id=profile_id, status=RideStatus.DRIVER_ASSIGNED.value, assigned_at=now)
        .execution_options(synchronize_session=False)
    )
    claimed = db.execute(
        update(DriverProfile)
        .where(DriverProfile.id == profile_id, DriverProfile.active_ride_id.is_(None))
        .values(active_ride_id=ride.id)
        .execution_options(synchronize_session=False)
    )
    if assigned.rowcount != 1 or claimed.rowcount != 1:
        raise ConflictError("This ride was just taken")  # rolled back by get_db

    offer.status = OfferStatus.ACCEPTED.value
    offer.resolved_at = now
    db.add(
        RideEvent(
            ride_id=ride.id,
            event_type=EventType.DRIVER_ASSIGNED.value,
            from_status=RideStatus.REQUESTED.value,
            to_status=RideStatus.DRIVER_ASSIGNED.value,
            actor_id=user.id,
            actor_role=Actor.DRIVER.value,
            details={
                "offer_id": str(offer.id),
                "distance_to_pickup_km": format(offer.distance_to_pickup_km, "f"),
            },
        )
    )
    try:
        db.commit()
    except IntegrityError as exc:  # last line of defence: the partial unique indexes
        db.rollback()
        raise ConflictError("Could not assign this ride") from exc
    return _reload(db, ride_id)


def reject_offer(
    db: Session,
    user: User,
    ride_id: uuid.UUID,
    config: MatchingConfig,
    now: datetime | None = None,
) -> OfferDecision:
    now = now or utcnow()
    profile_id = _driver_profile_id(db, user)

    ride = _lock_ride(db, ride_id)
    offer = _lock_offer(db, ride_id, profile_id) if ride is not None else None
    if ride is None or offer is None:
        raise NotFoundError("Ride not found")

    if offer.status == OfferStatus.REJECTED.value:
        db.rollback()  # idempotent: already rejected
        return OfferDecision(ride_id, OfferStatus.REJECTED.value)
    if offer.status != OfferStatus.OFFERED.value:
        raise OfferUnavailableError()

    if offer.expires_at <= now:
        _expire_offer(db, offer, now)
        db.commit()
        dispatch_quietly(db, ride_id, config, now)
        raise OfferExpiredError()

    offer.status = OfferStatus.REJECTED.value
    offer.resolved_at = now
    db.add(
        RideEvent(
            ride_id=ride.id,
            event_type=EventType.OFFER_REJECTED.value,
            actor_id=user.id,
            actor_role=Actor.DRIVER.value,
            details={"offer_id": str(offer.id), "driver_id": str(profile_id)},
        )
    )
    db.commit()
    dispatch_quietly(db, ride_id, config, now)  # offer it to the next driver right away
    return OfferDecision(ride_id, OfferStatus.REJECTED.value)