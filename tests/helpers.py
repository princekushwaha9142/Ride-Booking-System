import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import jwt
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from app.core.config import get_settings
from app.core.security import hash_password
from app.db.models.driver_profile import DriverProfile
from app.db.models.ride import Ride
from app.db.models.ride_offer import RideOffer
from app.db.models.user import User
from app.db.models.vehicle import Vehicle
from app.db.session import SessionLocal, engine
from app.services.fare_service import FareConfig, calculate_fare
from app.services.matching_service import MatchingConfig

DEFAULT_EMAIL = "rider@example.com"
DEFAULT_PASSWORD = "CorrectHorse1"


# --- Auth (Phase 3) --------------------------------------------------------------
def register(
    client: TestClient,
    *,
    email: str = DEFAULT_EMAIL,
    password: str = DEFAULT_PASSWORD,
    full_name: str = "Test Rider",
    role: str = "RIDER",
):
    return client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "full_name": full_name, "role": role},
    )


def login(client: TestClient, *, email: str = DEFAULT_EMAIL, password: str = DEFAULT_PASSWORD):
    return client.post("/api/v1/auth/login", json={"email": email, "password": password})


def refresh(client: TestClient, refresh_token: str):
    return client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token})


def logout(client: TestClient, refresh_token: str):
    return client.post("/api/v1/auth/logout", json={"refresh_token": refresh_token})


def auth_header(access_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}"}


def create_user_in_db(*, email: str, role: str, password: str = DEFAULT_PASSWORD) -> uuid.UUID:

    with SessionLocal() as db:
        user = User(
            email=email,
            password_hash=hash_password(password),
            full_name="Seeded User",
            role=role,
        )
        db.add(user)
        db.commit()
        return user.id


def make_token(
    sub: uuid.UUID | str,
    *,
    expires_in: timedelta = timedelta(minutes=5),
    token_type: str = "access",
    key: str | None = None,
) -> str:
    
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(sub),
        "type": token_type,
        "iat": now - timedelta(hours=1),
        "exp": now + expires_in,
    }
    return jwt.encode(payload, key or get_settings().secret_key, algorithm="HS256")


# --- Drivers and admin (Phase 4) ---------------------------------------------------
def login_tokens(client: TestClient, email: str, password: str = DEFAULT_PASSWORD) -> dict:
    response = login(client, email=email, password=password)
    assert response.status_code == 200, response.text
    return response.json()


def driver_payload(
    *,
    license_number: str = "RJ1420110012345",
    registration_number: str = "RJ14 CD 1234",
    **vehicle_overrides,
) -> dict:
    vehicle = {
        "registration_number": registration_number,
        "make": "Maruti",
        "model": "Dzire",
        "color": "White",
        "vehicle_type": "SEDAN",
    }
    vehicle.update(vehicle_overrides)
    return {"license_number": license_number, "vehicle": vehicle}


def onboard_driver(client: TestClient, n: int = 1) -> tuple[dict, dict]:

    email = f"driver{n}@example.com"
    assert register(client, email=email, full_name=f"Driver {n}", role="DRIVER").status_code == 201
    tokens = login_tokens(client, email)
    response = client.post(
        "/api/v1/drivers/me",
        json=driver_payload(
            license_number=f"RJ14201100123{n:02d}", registration_number=f"RJ14CD{n:04d}"
        ),
        headers=auth_header(tokens["access_token"]),
    )
    assert response.status_code == 201, response.text
    return tokens, response.json()


def admin_tokens(client: TestClient, email: str = "admin@example.com") -> dict:
    create_user_in_db(email=email, role="ADMIN")
    return login_tokens(client, email)


def review(client: TestClient, admin: dict, driver_id: str, status: str = "APPROVED", reason=None):
    body: dict = {"status": status}
    if reason is not None:
        body["reason"] = reason
    return client.patch(
        f"/api/v1/admin/drivers/{driver_id}/approval",
        json=body,
        headers=auth_header(admin["access_token"]),
    )


def set_availability(client: TestClient, tokens: dict, value: str):
    return client.patch(
        "/api/v1/drivers/me/availability",
        json={"availability": value},
        headers=auth_header(tokens["access_token"]),
    )


def get_my_driver(client: TestClient, tokens: dict):
    return client.get("/api/v1/drivers/me", headers=auth_header(tokens["access_token"]))


def create_driver_in_db(
    *, email: str, verification_status: str = "PENDING", availability: str = "OFFLINE"
) -> uuid.UUID:
    """Insert a driver user + profile directly. Returns the profile id."""
    user_id = create_user_in_db(email=email, role="DRIVER")
    with SessionLocal() as db:
        profile = DriverProfile(
            user_id=user_id,
            license_number="LIC" + uuid.uuid4().hex[:12].upper(),
            verification_status=verification_status,
            availability=availability,
        )
        db.add(profile)
        db.commit()
        return profile.id


def make_vehicle(profile_id: uuid.UUID, plate: str, *, active: bool = True) -> Vehicle:
    return Vehicle(
        driver_id=profile_id,
        registration_number=plate,
        make="Maruti",
        model="Dzire",
        color="White",
        vehicle_type="SEDAN",
        is_active=active,
    )


@contextmanager
def count_queries():
    statements: list[str] = []

    def _before(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _before)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _before)


# --- Rides and fares (Phase 5) ------------------------------------------------------
TEST_FARE_CONFIG = FareConfig(
    currency="INR",
    base_fare=Decimal("30.00"),
    per_km=Decimal("12.00"),
    per_minute=Decimal("1.50"),
    minimum_fare=Decimal("50.00"),
    booking_fee=Decimal("5.00"),
    tax_rate=Decimal("0.05"),
    cancellation_fee=Decimal("30.00"),
)

# 0.09 degrees of latitude is about 10 km, so the straight-line distance is 10.01 km
# and the estimated duration (30 km/h assumption) is 21 minutes.
PICKUP = {"latitude": 26.9, "longitude": 75.8, "address": "Pickup point"}
DESTINATION = {"latitude": 26.99, "longitude": 75.8, "address": "Destination point"}

_DRIVER_BOUND = {"DRIVER_ASSIGNED", "ARRIVED", "IN_PROGRESS"}


def ride_body(**overrides) -> dict:
    return {"pickup": PICKUP, "destination": DESTINATION, **overrides}


def me_id(client: TestClient, tokens: dict) -> str:
    response = client.get("/api/v1/users/me", headers=auth_header(tokens["access_token"]))
    return response.json()["id"]


def rider_session(client: TestClient, n: int = 1) -> dict:
    email = f"rider{n}@example.com"
    assert register(client, email=email, full_name=f"Rider {n}").status_code == 201
    return login_tokens(client, email)


def estimate(client: TestClient, tokens: dict, body: dict | None = None):
    return client.post(
        "/api/v1/rides/estimate",
        json=body or ride_body(),
        headers=auth_header(tokens["access_token"]),
    )


def request_ride(
    client: TestClient, tokens: dict, *, key: str | None = None, body: dict | None = None
):
    headers = {**auth_header(tokens["access_token"]), "Idempotency-Key": key or uuid.uuid4().hex}
    return client.post("/api/v1/rides", json=body or ride_body(), headers=headers)


def ride_action(client: TestClient, tokens: dict, ride_id: str, action: str, body=None):
    return client.post(
        f"/api/v1/rides/{ride_id}/{action}",
        json=body,
        headers=auth_header(tokens["access_token"]),
    )


def get_ride(client: TestClient, tokens: dict, ride_id: str):
    return client.get(f"/api/v1/rides/{ride_id}", headers=auth_header(tokens["access_token"]))


def get_events(client: TestClient, tokens: dict, ride_id: str):
    return client.get(
        f"/api/v1/rides/{ride_id}/events", headers=auth_header(tokens["access_token"])
    )


def count_rows(table: str) -> int:
    with SessionLocal() as db:
        return db.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()  # trusted literal


def db_scalar(sql: str, **params):
    with SessionLocal() as db:
        return db.execute(text(sql), params).scalar_one_or_none()


def assign_ride_in_db(ride_id: str | uuid.UUID, driver_profile_id: str | uuid.UUID) -> None:
    """Attach a driver to a ride directly and mark it assigned (bypasses matching)."""
    ride, driver = uuid.UUID(str(ride_id)), uuid.UUID(str(driver_profile_id))
    with SessionLocal() as db:
        db.execute(
            text(
                "UPDATE rides SET driver_id = :d, status = 'DRIVER_ASSIGNED', "
                "assigned_at = now() WHERE id = :r"
            ),
            {"d": driver, "r": ride},
        )
        db.execute(
            text("UPDATE driver_profiles SET active_ride_id = :r WHERE id = :d"),
            {"d": driver, "r": ride},
        )
        db.commit()


def set_ride_started_minutes_ago(ride_id: str, minutes: int) -> None:
    with SessionLocal() as db:
        db.execute(
            text("UPDATE rides SET started_at = now() - make_interval(mins => :m) WHERE id = :r"),
            {"m": minutes, "r": uuid.UUID(str(ride_id))},
        )
        db.commit()


def assigned_ride(client: TestClient):
    """A rider, a driver, and a ride already assigned to that driver."""
    rider = rider_session(client, 1)
    driver, profile = onboard_driver(client, 1)
    ride_id = request_ride(client, rider).json()["id"]
    assign_ride_in_db(ride_id, profile["id"])
    return rider, driver, ride_id, profile


def build_ride(
    *,
    rider_id: uuid.UUID,
    status: str = "REQUESTED",
    driver_id: uuid.UUID | None = None,
    created_at: datetime | None = None,
) -> Ride:
    """An in-memory Ride with valid defaults (not yet saved)."""
    snapshot = calculate_fare(
        Decimal("10.01"), 21, TEST_FARE_CONFIG,
        is_estimate=True, distance_source="haversine_straight_line",
    ).to_dict()
    now = datetime.now(timezone.utc)
    ride = Ride(
        id=uuid.uuid4(),
        rider_id=rider_id,
        driver_id=driver_id,
        status=status,
        pickup_lat=Decimal("26.900000"),
        pickup_lng=Decimal("75.800000"),
        dest_lat=Decimal("26.990000"),
        dest_lng=Decimal("75.800000"),
        distance_km=Decimal("10.01"),
        estimated_duration_min=21,
        currency="INR",
        estimated_fare=Decimal("195.95"),
        fare_snapshot=snapshot,
    )
    if created_at is not None:
        ride.created_at = created_at
    if status == "COMPLETED":
        ride.final_fare = Decimal("195.95")
        ride.final_fare_snapshot = snapshot
        ride.completed_at = now
    if status == "CANCELLED":
        ride.cancelled_by = "RIDER"
        ride.cancelled_at = now
    return ride


def insert_ride(**kwargs) -> uuid.UUID:

    ride = build_ride(**kwargs)
    with SessionLocal() as db:
        db.add(ride)
        db.flush()
        if ride.status in _DRIVER_BOUND and ride.driver_id is not None:
            db.execute(
                text("UPDATE driver_profiles SET active_ride_id = :r WHERE id = :d"),
                {"r": ride.id, "d": ride.driver_id},
            )
        db.commit()
        return ride.id


def set_active_ride_in_db(profile_id: str | uuid.UUID) -> uuid.UUID:

    rider_id = create_user_in_db(email=f"rider-{uuid.uuid4().hex[:8]}@example.com", role="RIDER")
    return insert_ride(
        rider_id=rider_id, driver_id=uuid.UUID(str(profile_id)), status="DRIVER_ASSIGNED"
    )


# --- Matching (Phase 6) ---------------------------------------------------------------
TEST_MATCHING_CONFIG = MatchingConfig(
    offer_ttl=timedelta(seconds=20),
    request_timeout=timedelta(seconds=180),
    radius_km=Decimal("5"),
    location_max_age=timedelta(seconds=60),
)


def db_rows(sql: str, **params) -> list:
    with SessionLocal() as db:
        return list(db.execute(text(sql), params).all())


def set_driver_location_in_db(
    profile_id: str | uuid.UUID, lat: float, lng: float, *, age_seconds: float = 0
) -> None:
    with SessionLocal() as db:
        db.execute(
            text(
                "UPDATE driver_profiles SET last_lat = :lat, last_lng = :lng, "
                "last_location_at = now() - make_interval(secs => :age) WHERE id = :p"
            ),
            {
                "lat": Decimal(str(lat)),
                "lng": Decimal(str(lng)),
                "age": float(age_seconds),
                "p": uuid.UUID(str(profile_id)),
            },
        )
        db.commit()


def online_driver(
    client: TestClient,
    admin: dict,
    n: int,
    *,
    lat: float = 26.905,
    lng: float = 75.8,
    age_seconds: float = 0,
) -> tuple[dict, dict]:
    tokens, profile = onboard_driver(client, n)
    assert review(client, admin, profile["id"]).status_code == 200
    assert set_availability(client, tokens, "ONLINE").status_code == 200
    set_driver_location_in_db(profile["id"], lat, lng, age_seconds=age_seconds)
    return tokens, profile


def matching_world(client: TestClient):
    admin = admin_tokens(client)
    rider = rider_session(client, 1)
    a, pa = online_driver(client, admin, 1, lat=26.905)
    b, pb = online_driver(client, admin, 2, lat=26.92)
    return admin, rider, (a, pa), (b, pb)


def get_offer(client: TestClient, tokens: dict):
    return client.get("/api/v1/drivers/me/offer", headers=auth_header(tokens["access_token"]))


def run_tick(client: TestClient, admin: dict):
    return client.post(
        "/api/v1/admin/dispatch/tick", headers=auth_header(admin["access_token"])
    )


def offer_statuses(ride_id: str | uuid.UUID) -> dict[str, str]:
    """{driver_profile_id: offer_status} for a ride."""
    rows = db_rows(
        "SELECT driver_id, status FROM ride_offers WHERE ride_id = :r",
        r=uuid.UUID(str(ride_id)),
    )
    return {str(driver_id): status for driver_id, status in rows}


def expire_offers_in_db(ride_id: str | uuid.UUID) -> None:
    with SessionLocal() as db:
        db.execute(
            text(
                "UPDATE ride_offers SET offered_at = now() - interval '1 minute', "
                "expires_at = now() - interval '1 second' "
                "WHERE ride_id = :r AND status = 'OFFERED'"
            ),
            {"r": uuid.UUID(str(ride_id))},
        )
        db.commit()


def age_ride_in_db(ride_id: str | uuid.UUID, seconds: float) -> None:
    with SessionLocal() as db:
        db.execute(
            text("UPDATE rides SET requested_at = now() - make_interval(secs => :s) WHERE id = :r"),
            {"s": float(seconds), "r": uuid.UUID(str(ride_id))},
        )
        db.commit()


def build_offer(*, ride_id: uuid.UUID, driver_id: uuid.UUID, status: str = "OFFERED") -> RideOffer:
    now = datetime.now(timezone.utc)
    offer = RideOffer(
        ride_id=ride_id,
        driver_id=driver_id,
        status=status,
        distance_to_pickup_km=Decimal("1.00"),
        offered_at=now,
        expires_at=now + timedelta(seconds=20),
    )
    if status != "OFFERED":
        offer.resolved_at = now
    return offer