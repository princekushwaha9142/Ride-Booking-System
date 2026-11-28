import uuid
from datetime import datetime, timedelta, timezone

import jwt
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.security import hash_password
from app.db.models.user import User
from app.db.session import SessionLocal
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone 
from decimal import Decimal

from sqlalchemy import text  

from app.db.models.ride import Ride
from app.services.fare_service import FareConfig, calculate_fare
from sqlalchemy import event, text

from app.db.models.driver_profile import DriverProfile
from app.db.models.vehicle import Vehicle
from app.db.session import engine

DEFAULT_EMAIL = "rider@example.com"
DEFAULT_PASSWORD = "CorrectHorse1"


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
    """Insert a user directly (used for roles that cannot self-register, like ADMIN)."""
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
    """Build a JWT by hand, to test expired / wrong-key / wrong-type tokens."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(sub),
        "type": token_type,
        "iat": now - timedelta(hours=1),
        "exp": now + expires_in,
    }
    return jwt.encode(payload, key or get_settings().secret_key, algorithm="HS256")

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
    """Register a driver, log in, and submit an application. Returns (tokens, profile)."""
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
    
    user_id = create_user_in_db(email=email, role="DRIVER")
    with SessionLocal() as db:
        profile = DriverProfile(
            user_id=user_id,
            license_number="RJ1420110099999",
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


def set_active_ride_in_db(profile_id: str | uuid.UUID) -> None:
    with SessionLocal() as db:
        db.execute(
            text("UPDATE driver_profiles SET active_ride_id = :ride WHERE id = :pid"),
            {"ride": uuid.uuid4(), "pid": profile_id},
        )
        db.commit()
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
    """Stands in for Phase 6's `accept`: attach the driver and mark the ride assigned."""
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
    """Save a ride directly (and attach it to the driver if the status requires it)."""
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
    """Give the driver a REAL assigned ride (a rider and ride are created for it)."""
    rider_id = create_user_in_db(email=f"rider-{uuid.uuid4().hex[:8]}@example.com", role="RIDER")
    return insert_ride(
        rider_id=rider_id, driver_id=uuid.UUID(str(profile_id)), status="DRIVER_ASSIGNED"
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