import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.services.fare_service import calculate_fare
from tests.helpers import (
    TEST_FARE_CONFIG,
    assigned_ride,
    auth_header,
    db_scalar,
    get_events,
    get_ride,
    onboard_driver,
    request_ride,
    ride_action,
    rider_session,
    set_ride_started_minutes_ago,
)


def _event_types(client, tokens, ride_id) -> list[str]:
    return [e["event_type"] for e in get_events(client, tokens, ride_id).json()]


# --- Happy path --------------------------------------------------------------
def test_full_lifecycle_computes_final_fare_and_frees_the_driver(client: TestClient) -> None:
    rider, driver, ride_id, profile = assigned_ride(client)
    assert db_scalar(
        "SELECT active_ride_id FROM driver_profiles WHERE id = :p", p=uuid.UUID(profile["id"])
    ) == uuid.UUID(ride_id)

    arrived = ride_action(client, driver, ride_id, "arrive")
    assert arrived.status_code == 200
    assert arrived.json()["status"] == "ARRIVED" and arrived.json()["arrived_at"]

    started = ride_action(client, driver, ride_id, "start")
    assert started.json()["status"] == "IN_PROGRESS" and started.json()["started_at"]

    set_ride_started_minutes_ago(ride_id, 19)  # measured duration becomes 20 minutes
    done = ride_action(client, driver, ride_id, "complete")
    assert done.status_code == 200
    ride = done.json()
    assert ride["status"] == "COMPLETED"
    assert ride["completed_at"]

    expected = calculate_fare(
        Decimal("10.01"), 20, TEST_FARE_CONFIG,
        is_estimate=False, distance_source="haversine_straight_line",
    )
    assert expected.total == Decimal("194.38")
    assert ride["final_fare"] == "194.38"
    assert ride["final_fare_breakdown"]["is_estimate"] is False
    assert ride["final_fare_breakdown"]["duration_min"] == 20
    assert ride["estimated_fare"] == "195.95"  # the original quote is preserved

    assert db_scalar(
        "SELECT active_ride_id FROM driver_profiles WHERE id = :p", p=uuid.UUID(profile["id"])
    ) is None
    assert _event_types(client, rider, ride_id) == [
        "RIDE_REQUESTED", "DRIVER_ARRIVED", "RIDE_STARTED", "RIDE_COMPLETED",
    ]


def test_events_record_from_and_to_status_in_order(client: TestClient) -> None:
    rider, driver, ride_id, _ = assigned_ride(client)
    ride_action(client, driver, ride_id, "arrive")
    events = get_events(client, rider, ride_id).json()
    last = events[-1]
    assert (last["from_status"], last["to_status"], last["actor_role"]) == (
        "DRIVER_ASSIGNED", "ARRIVED", "DRIVER",
    )


def test_driver_active_ride_endpoint(client: TestClient) -> None:
    rider = rider_session(client, 1)
    driver, profile = onboard_driver(client, 1)
    url = "/api/v1/drivers/me/active-ride"
    assert client.get(url, headers=auth_header(driver["access_token"])).status_code == 404

    from tests.helpers import assign_ride_in_db

    ride_id = request_ride(client, rider).json()["id"]
    assign_ride_in_db(ride_id, profile["id"])
    response = client.get(url, headers=auth_header(driver["access_token"]))
    assert response.status_code == 200
    assert response.json()["id"] == ride_id


# --- The server decides what is allowed --------------------------------------------
def test_cannot_skip_states(client: TestClient) -> None:
    _, driver, ride_id, _ = assigned_ride(client)
    for action in ("start", "complete"):  # still only DRIVER_ASSIGNED
        response = ride_action(client, driver, ride_id, action)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "invalid_ride_transition"
    ride_action(client, driver, ride_id, "arrive")
    assert ride_action(client, driver, ride_id, "complete").status_code == 409


def test_driver_cannot_act_on_a_ride_that_is_not_assigned_to_them(client: TestClient) -> None:
    rider = rider_session(client, 1)
    driver, _ = onboard_driver(client, 1)
    ride_id = request_ride(client, rider).json()["id"]  # still REQUESTED, no driver
    assert ride_action(client, driver, ride_id, "arrive").status_code == 404


def test_another_driver_cannot_move_the_ride(client: TestClient) -> None:
    _, _, ride_id, _ = assigned_ride(client)
    intruder, _ = onboard_driver(client, 2)
    for action in ("arrive", "start", "complete"):
        assert ride_action(client, intruder, ride_id, action).status_code == 404


def test_riders_cannot_use_driver_actions_and_clients_cannot_set_status(
    client: TestClient,
) -> None:
    rider, _, ride_id, _ = assigned_ride(client)
    for action in ("arrive", "start", "complete"):
        assert ride_action(client, rider, ride_id, action).status_code == 403
    patch = client.patch(
        f"/api/v1/rides/{ride_id}",
        json={"status": "COMPLETED"},
        headers=auth_header(rider["access_token"]),
    )
    assert patch.status_code in (404, 405)  # no such endpoint exists
    assert get_ride(client, rider, ride_id).json()["status"] == "DRIVER_ASSIGNED"


def test_transition_endpoints_require_authentication(client: TestClient) -> None:
    for action in ("arrive", "start", "complete", "cancel"):
        assert client.post(f"/api/v1/rides/{uuid.uuid4()}/{action}").status_code == 401


# --- Idempotent actions ----------------------------------------------------------
def test_repeating_arrive_start_and_complete_is_safe(client: TestClient) -> None:
    rider, driver, ride_id, _ = assigned_ride(client)
    for _ in range(2):
        assert ride_action(client, driver, ride_id, "arrive").status_code == 200
    for _ in range(2):
        assert ride_action(client, driver, ride_id, "start").status_code == 200
    set_ride_started_minutes_ago(ride_id, 10)
    first = ride_action(client, driver, ride_id, "complete").json()
    second = ride_action(client, driver, ride_id, "complete")
    assert second.status_code == 200
    assert second.json()["final_fare"] == first["final_fare"]  # not recalculated
    assert _event_types(client, rider, ride_id).count("RIDE_COMPLETED") == 1


# --- Rider cancellation ------------------------------------------------------------
def test_cancelling_before_assignment_is_free(client: TestClient, rider_tokens: dict) -> None:
    ride_id = request_ride(client, rider_tokens).json()["id"]
    response = ride_action(client, rider_tokens, ride_id, "cancel", {"reason": "Changed my mind"})
    assert response.status_code == 200
    assert response.json() == {
        "ride_id": ride_id, "status": "CANCELLED",
        "cancelled_by": "RIDER", "cancellation_fee": "0.00",
    }
    ride = get_ride(client, rider_tokens, ride_id).json()
    assert ride["cancellation_reason"] == "Changed my mind"
    assert ride["cancelled_at"]
    assert _event_types(client, rider_tokens, ride_id) == [
        "RIDE_REQUESTED", "RIDE_CANCELLED_BY_RIDER",
    ]


def test_cancelling_after_assignment_charges_the_fee_and_frees_the_driver(
    client: TestClient,
) -> None:
    rider, _, ride_id, profile = assigned_ride(client)
    response = ride_action(client, rider, ride_id, "cancel")
    assert response.status_code == 200
    assert response.json()["cancellation_fee"] == "30.00"
    assert db_scalar(
        "SELECT active_ride_id FROM driver_profiles WHERE id = :p", p=uuid.UUID(profile["id"])
    ) is None


def test_cancel_is_idempotent(client: TestClient, rider_tokens: dict) -> None:
    ride_id = request_ride(client, rider_tokens).json()["id"]
    assert ride_action(client, rider_tokens, ride_id, "cancel").status_code == 200
    assert ride_action(client, rider_tokens, ride_id, "cancel").status_code == 200
    assert _event_types(client, rider_tokens, ride_id).count("RIDE_CANCELLED_BY_RIDER") == 1


def test_cannot_cancel_a_ride_in_progress_or_completed(client: TestClient) -> None:
    rider, driver, ride_id, _ = assigned_ride(client)
    ride_action(client, driver, ride_id, "arrive")
    ride_action(client, driver, ride_id, "start")
    assert ride_action(client, rider, ride_id, "cancel").status_code == 409
    set_ride_started_minutes_ago(ride_id, 5)
    ride_action(client, driver, ride_id, "complete")
    assert ride_action(client, rider, ride_id, "cancel").status_code == 409


def test_cancel_by_a_stranger_returns_404_and_long_reason_returns_422(
    client: TestClient, rider_tokens: dict
) -> None:
    ride_id = request_ride(client, rider_tokens).json()["id"]
    stranger = rider_session(client, 2)
    assert ride_action(client, stranger, ride_id, "cancel").status_code == 404
    too_long = ride_action(client, rider_tokens, ride_id, "cancel", {"reason": "x" * 300})
    assert too_long.status_code == 422


# --- Driver release (re-match) ----------------------------------------------------------
def test_driver_cancel_releases_the_ride_back_to_the_queue(client: TestClient) -> None:
    rider, driver, ride_id, profile = assigned_ride(client)
    response = ride_action(client, driver, ride_id, "cancel", {"reason": "Flat tyre"})
    assert response.status_code == 200
    assert response.json()["status"] == "REQUESTED"
    assert response.json()["cancelled_by"] is None  # the ride itself is NOT cancelled

    ride = get_ride(client, rider, ride_id).json()
    assert ride["status"] == "REQUESTED"
    assert ride["driver"] is None and ride["assigned_at"] is None
    assert db_scalar(
        "SELECT active_ride_id FROM driver_profiles WHERE id = :p", p=uuid.UUID(profile["id"])
    ) is None
    assert _event_types(client, rider, ride_id)[-1] == "DRIVER_RELEASED"

    # The released driver can no longer touch the ride (so a retry is a 404).
    assert ride_action(client, driver, ride_id, "cancel").status_code == 404
    assert ride_action(client, driver, ride_id, "arrive").status_code == 404