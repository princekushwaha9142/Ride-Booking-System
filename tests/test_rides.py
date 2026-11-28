from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.db.session import SessionLocal
from app.db.models.user import User
from app.schemas.ride import RideCreate
from app.services import ride_service
from app.services.distance import HaversineDistanceProvider
from app.services.fare_service import calculate_fare
from tests.helpers import (
    DESTINATION,
    PICKUP,
    TEST_FARE_CONFIG,
    assigned_ride,
    auth_header,
    count_rows,
    db_scalar,
    estimate,
    get_events,
    get_ride,
    me_id,
    onboard_driver,
    request_ride,
    ride_action,
    ride_body,
    rider_session,
)
import uuid


# --- Estimate ----------------------------------------------------------------
def test_estimate_returns_labelled_breakdown_and_creates_nothing(
    client: TestClient, rider_tokens: dict
) -> None:
    response = estimate(client, rider_tokens)
    assert response.status_code == 200
    body = response.json()
    assert body["is_estimate"] is True
    assert body["distance_source"] == "haversine_straight_line"
    assert body["distance_km"] == "10.01"
    assert body["duration_min"] == 21
    assert body["total"] == "195.95"  # money is a STRING in JSON
    assert count_rows("rides") == 0


def test_estimate_matches_the_fare_service(client: TestClient, rider_tokens: dict) -> None:
    body = estimate(client, rider_tokens).json()
    expected = calculate_fare(
        Decimal(body["distance_km"]), body["duration_min"], TEST_FARE_CONFIG,
        is_estimate=True, distance_source="haversine_straight_line",
    )
    assert Decimal(body["total"]) == expected.total


def test_estimate_requires_rider_role(client: TestClient) -> None:
    assert client.post("/api/v1/rides/estimate", json=ride_body()).status_code == 401
    driver, _ = onboard_driver(client)
    assert estimate(client, driver).status_code == 403


@pytest.mark.parametrize(
    "body",
    [
        ride_body(pickup={**PICKUP, "latitude": 91}),
        ride_body(pickup={**PICKUP, "longitude": -181}),
        {"pickup": PICKUP},  # destination missing
        ride_body(destination={**DESTINATION, "address": "x" * 300}),
    ],
)
def test_estimate_rejects_invalid_coordinates_and_fields(
    client: TestClient, rider_tokens: dict, body: dict
) -> None:
    response = estimate(client, rider_tokens, body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_estimate_rejects_trips_that_are_too_short_or_too_long(
    client: TestClient, rider_tokens: dict
) -> None:
    same_spot = estimate(client, rider_tokens, ride_body(destination=PICKUP))
    assert same_spot.status_code == 422
    assert same_spot.json()["error"]["code"] == "invalid_request"

    far = estimate(client, rider_tokens, ride_body(destination={**DESTINATION, "latitude": 80}))
    assert far.status_code == 422
    assert far.json()["error"]["code"] == "invalid_request"


# --- Create ------------------------------------------------------------------
def test_create_ride_returns_201_with_snapshot_and_first_event(
    client: TestClient, rider_tokens: dict
) -> None:
    response = request_ride(client, rider_tokens)
    assert response.status_code == 201
    assert "idempotent-replay" not in response.headers
    ride = response.json()
    assert ride["status"] == "REQUESTED"
    assert ride["driver"] is None
    assert ride["estimated_fare"] == "195.95"
    assert ride["estimated_fare_breakdown"]["total"] == "195.95"
    assert ride["final_fare"] is None
    assert ride["rider"]["full_name"] == "Test Rider"

    events = get_events(client, rider_tokens, ride["id"]).json()
    assert [e["event_type"] for e in events] == ["RIDE_REQUESTED"]
    assert events[0]["from_status"] is None and events[0]["to_status"] == "REQUESTED"


def test_money_columns_are_numeric_in_the_database(client: TestClient, rider_tokens: dict) -> None:
    request_ride(client, rider_tokens)
    for column in ("estimated_fare", "final_fare", "cancellation_fee"):
        data_type = db_scalar(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'rides' AND column_name = :c",
            c=column,
        )
        assert data_type == "numeric"
    assert db_scalar("SELECT estimated_fare FROM rides") == Decimal("195.95")


def test_driver_cannot_create_a_ride(client: TestClient) -> None:
    driver, _ = onboard_driver(client)
    assert request_ride(client, driver).status_code == 403


def test_create_ride_requires_authentication(client: TestClient) -> None:
    response = client.post("/api/v1/rides", json=ride_body(), headers={"Idempotency-Key": "k" * 12})
    assert response.status_code == 401


# --- Idempotency ---------------------------------------------------------------
def test_same_key_and_body_replays_the_same_ride(client: TestClient, rider_tokens: dict) -> None:
    first = request_ride(client, rider_tokens, key="booking-key-0001")
    second = request_ride(client, rider_tokens, key="booking-key-0001")
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.headers["idempotent-replay"] == "true"
    assert second.json()["id"] == first.json()["id"]
    assert count_rows("rides") == 1
    assert count_rows("ride_events") == 1


def test_same_key_with_a_different_body_is_rejected(
    client: TestClient, rider_tokens: dict
) -> None:
    request_ride(client, rider_tokens, key="booking-key-0002")
    other = ride_body(destination={**DESTINATION, "latitude": 27.0})
    response = request_ride(client, rider_tokens, key="booking-key-0002", body=other)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "idempotency_key_reused"
    assert count_rows("rides") == 1


def test_replay_returns_the_rides_current_state(client: TestClient, rider_tokens: dict) -> None:
    first = request_ride(client, rider_tokens, key="booking-key-0003").json()
    ride_action(client, rider_tokens, first["id"], "cancel")
    replay = request_ride(client, rider_tokens, key="booking-key-0003")
    assert replay.status_code == 200
    assert replay.json()["status"] == "CANCELLED"


@pytest.mark.parametrize("key", ["short", "has spaces in it!", "x" * 200])
def test_invalid_idempotency_key_returns_422(
    client: TestClient, rider_tokens: dict, key: str
) -> None:
    assert request_ride(client, rider_tokens, key=key).status_code == 422


def test_missing_idempotency_key_returns_422(client: TestClient, rider_tokens: dict) -> None:
    response = client.post(
        "/api/v1/rides", json=ride_body(), headers=auth_header(rider_tokens["access_token"])
    )
    assert response.status_code == 422


def test_different_riders_can_use_the_same_key(client: TestClient, rider_tokens: dict) -> None:
    other = rider_session(client, 2)
    a = request_ride(client, rider_tokens, key="shared-key-0001")
    b = request_ride(client, other, key="shared-key-0001")
    assert a.status_code == b.status_code == 201
    assert a.json()["id"] != b.json()["id"]


def test_concurrent_requests_with_the_same_key_create_exactly_one_ride(
    client: TestClient, rider_tokens: dict
) -> None:
    rider_id = uuid.UUID(me_id(client, rider_tokens))
    payload = RideCreate(**ride_body())
    provider = HaversineDistanceProvider(Decimal("30"))

    def attempt(_: int) -> tuple[str, bool]:
        with SessionLocal() as db:
            rider = db.get(User, rider_id)
            ride, created = ride_service.create_ride(
                db, rider, payload, "concurrent-key-01", provider, TEST_FARE_CONFIG
            )
            return str(ride.id), created

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))

    assert len({ride_id for ride_id, _ in results}) == 1  # both got the SAME ride
    assert sorted(created for _, created in results) == [False, True]  # one created, one replay
    assert count_rows("rides") == 1


# --- One active ride per rider ---------------------------------------------------
def test_second_active_ride_is_rejected_even_with_a_new_key(
    client: TestClient, rider_tokens: dict
) -> None:
    assert request_ride(client, rider_tokens).status_code == 201
    response = request_ride(client, rider_tokens)  # different random key
    assert response.status_code == 409
    assert "active ride" in response.json()["error"]["message"]
    assert count_rows("rides") == 1


def test_rider_can_book_again_after_cancelling(client: TestClient, rider_tokens: dict) -> None:
    first = request_ride(client, rider_tokens).json()
    assert ride_action(client, rider_tokens, first["id"], "cancel").status_code == 200
    assert request_ride(client, rider_tokens).status_code == 201


# --- Ownership and privacy ---------------------------------------------------------
def test_ride_detail_is_visible_only_to_owner_assigned_driver_and_admin(
    client: TestClient,
) -> None:
    from tests.helpers import admin_tokens

    rider, driver, ride_id, _ = assigned_ride(client)
    stranger = rider_session(client, 2)
    other_driver, _ = onboard_driver(client, 2)

    assert get_ride(client, rider, ride_id).status_code == 200
    assert get_ride(client, driver, ride_id).status_code == 200
    assert get_ride(client, admin_tokens(client), ride_id).status_code == 200
    assert get_ride(client, stranger, ride_id).status_code == 404
    assert get_ride(client, other_driver, ride_id).status_code == 404
    assert get_events(client, stranger, ride_id).status_code == 404


def test_detail_edge_cases(client: TestClient, rider_tokens: dict) -> None:
    assert get_ride(client, rider_tokens, str(uuid.uuid4())).status_code == 404
    assert get_ride(client, rider_tokens, "not-a-uuid").status_code == 422
    assert client.get(f"/api/v1/rides/{uuid.uuid4()}").status_code == 401


def test_driver_view_contains_no_private_contact_or_license_data(client: TestClient) -> None:
    _, driver, ride_id, _ = assigned_ride(client)
    text = get_ride(client, driver, ride_id).text
    assert "rider1@example.com" not in text
    assert "RJ1420110012301" not in text  # the driver's own license number
    ride = get_ride(client, driver, ride_id).json()
    assert ride["driver"]["vehicle"]["registration_number"] == "RJ14CD0001"