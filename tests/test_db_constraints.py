
import uuid

from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.db.models.ride_event import RideEvent
from app.db.models.user import User
from app.db.session import SessionLocal
from tests.helpers import (
    build_offer,
    build_ride,
    create_driver_in_db,
    create_user_in_db,
    db_scalar,
    insert_ride,
    make_vehicle,
)


# --- Users (Phase 3) -----------------------------------------------------------
def _user(email: str, role: str = "RIDER") -> User:
    return User(email=email, password_hash="hash", full_name="X", role=role)


def test_check_constraint_rejects_unknown_role() -> None:
    with SessionLocal() as db:
        db.add(_user("a@example.com", role="HACKER"))
        with pytest.raises(IntegrityError):
            db.commit()


def test_unique_constraint_is_case_insensitive() -> None:
    with SessionLocal() as db:
        db.add(_user("a@example.com"))
        db.commit()
    with SessionLocal() as db:
        db.add(_user("A@Example.com"))
        with pytest.raises(IntegrityError):
            db.commit()


# --- Drivers and vehicles (Phase 4) ----------------------------------------------
def test_unapproved_driver_cannot_be_online_at_database_level() -> None:
    with pytest.raises(IntegrityError):
        create_driver_in_db(
            email="d@example.com", verification_status="PENDING", availability="ONLINE"
        )


def test_approved_driver_can_be_online_at_database_level() -> None:
    create_driver_in_db(
        email="d@example.com", verification_status="APPROVED", availability="ONLINE"
    )


def test_unknown_verification_status_is_rejected_by_database() -> None:
    with pytest.raises(IntegrityError):
        create_driver_in_db(email="d@example.com", verification_status="MAYBE")


def test_only_one_active_vehicle_per_driver() -> None:
    profile_id = create_driver_in_db(email="d@example.com")
    with SessionLocal() as db:
        db.add(make_vehicle(profile_id, "AAA1111"))
        db.commit()

    with SessionLocal() as db:
        db.add(make_vehicle(profile_id, "BBB2222"))
        with pytest.raises(IntegrityError):
            db.commit()

    with SessionLocal() as db:  # an inactive second vehicle is fine
        db.add(make_vehicle(profile_id, "CCC3333", active=False))
        db.commit()


# --- Rides (Phase 5) ---------------------------------------------------------------
def _rider() -> uuid.UUID:
    return create_user_in_db(email=f"rider-{uuid.uuid4().hex[:6]}@example.com", role="RIDER")


def test_a_rider_cannot_have_two_active_rides() -> None:
    rider = _rider()
    insert_ride(rider_id=rider, status="REQUESTED")
    with SessionLocal() as db:
        db.add(build_ride(rider_id=rider, status="REQUESTED"))
        with pytest.raises(IntegrityError):
            db.commit()


def test_a_rider_can_have_many_finished_rides_and_one_active() -> None:
    rider = _rider()
    driver = create_driver_in_db(email="d@example.com")
    insert_ride(rider_id=rider, status="COMPLETED", driver_id=driver)
    insert_ride(rider_id=rider, status="COMPLETED", driver_id=driver)
    insert_ride(rider_id=rider, status="CANCELLED")
    insert_ride(rider_id=rider, status="REQUESTED")


def test_a_driver_cannot_hold_two_active_rides() -> None:
    driver = create_driver_in_db(email="d@example.com")
    insert_ride(rider_id=_rider(), status="DRIVER_ASSIGNED", driver_id=driver)
    with SessionLocal() as db:
        db.add(build_ride(rider_id=_rider(), status="ARRIVED", driver_id=driver))
        with pytest.raises(IntegrityError):
            db.commit()


def test_assigned_ride_requires_a_driver() -> None:
    with SessionLocal() as db:
        db.add(build_ride(rider_id=_rider(), status="DRIVER_ASSIGNED", driver_id=None))
        with pytest.raises(IntegrityError):
            db.commit()


def test_completed_ride_requires_a_final_fare() -> None:
    driver = create_driver_in_db(email="d@example.com")
    ride = build_ride(rider_id=_rider(), status="COMPLETED", driver_id=driver)
    ride.final_fare = None
    with SessionLocal() as db:
        db.add(ride)
        with pytest.raises(IntegrityError):
            db.commit()


def test_unknown_ride_status_and_negative_fare_are_rejected() -> None:
    with SessionLocal() as db:
        db.add(build_ride(rider_id=_rider(), status="TELEPORTED"))
        with pytest.raises(IntegrityError):
            db.commit()

    ride = build_ride(rider_id=_rider())
    ride.estimated_fare = Decimal("-1.00")
    with SessionLocal() as db:
        db.add(ride)
        with pytest.raises(IntegrityError):
            db.commit()


def test_drivers_active_ride_must_be_a_real_ride() -> None:
    profile_id = create_driver_in_db(email="d@example.com")
    with SessionLocal() as db:
        with pytest.raises(IntegrityError):
            db.execute(
                text("UPDATE driver_profiles SET active_ride_id = :r WHERE id = :p"),
                {"r": uuid.uuid4(), "p": profile_id},
            )
            db.commit()


def test_ride_events_are_append_only() -> None:
    ride_id = insert_ride(rider_id=_rider(), status="REQUESTED")
    with SessionLocal() as db:
        db.add(RideEvent(ride_id=ride_id, event_type="RIDE_REQUESTED", actor_role="RIDER"))
        db.commit()

    with SessionLocal() as db:
        with pytest.raises(DBAPIError):
            db.execute(text("UPDATE ride_events SET event_type = 'TAMPERED'"))
    with SessionLocal() as db:
        with pytest.raises(DBAPIError):
            db.execute(text("DELETE FROM ride_events"))
    assert db_scalar("SELECT event_type FROM ride_events") == "RIDE_REQUESTED"


# --- Offers and driver location (Phase 6) ------------------------------------------
def test_a_ride_has_at_most_one_live_offer() -> None:
    ride_id = insert_ride(rider_id=_rider(), status="REQUESTED")
    first = create_driver_in_db(email="d1@example.com")
    second = create_driver_in_db(email="d2@example.com")
    with SessionLocal() as db:
        db.add(build_offer(ride_id=ride_id, driver_id=first))
        db.add(build_offer(ride_id=ride_id, driver_id=second))
        with pytest.raises(IntegrityError):
            db.commit()


def test_a_driver_has_at_most_one_pending_offer() -> None:
    driver = create_driver_in_db(email="d@example.com")
    ride_a = insert_ride(rider_id=_rider(), status="REQUESTED")
    ride_b = insert_ride(rider_id=_rider(), status="REQUESTED")
    with SessionLocal() as db:
        db.add(build_offer(ride_id=ride_a, driver_id=driver))
        db.add(build_offer(ride_id=ride_b, driver_id=driver))
        with pytest.raises(IntegrityError):
            db.commit()


def test_a_driver_is_never_offered_the_same_ride_twice() -> None:
    ride_id = insert_ride(rider_id=_rider(), status="REQUESTED")
    driver = create_driver_in_db(email="d@example.com")
    with SessionLocal() as db:
        db.add(build_offer(ride_id=ride_id, driver_id=driver, status="REJECTED"))
        db.commit()
    with SessionLocal() as db:
        db.add(build_offer(ride_id=ride_id, driver_id=driver))
        with pytest.raises(IntegrityError):
            db.commit()


def test_a_closed_offer_needs_a_resolution_time() -> None:
    ride_id = insert_ride(rider_id=_rider(), status="REQUESTED")
    driver = create_driver_in_db(email="d@example.com")
    offer = build_offer(ride_id=ride_id, driver_id=driver, status="EXPIRED")
    offer.resolved_at = None
    with SessionLocal() as db:
        db.add(offer)
        with pytest.raises(IntegrityError):
            db.commit()


def test_driver_location_is_all_or_nothing_and_in_range() -> None:
    profile = create_driver_in_db(email="d@example.com")
    for sql in (
        "UPDATE driver_profiles SET last_lat = 26.9 WHERE id = :p",  # lat without lng/time
        "UPDATE driver_profiles SET last_lat = 95, last_lng = 75.8, "
        "last_location_at = now() WHERE id = :p",  # latitude out of range
    ):
        with SessionLocal() as db:
            with pytest.raises(IntegrityError):
                db.execute(text(sql), {"p": profile})
                db.commit()