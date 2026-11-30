import uuid

import pytest
from fastapi.testclient import TestClient

from tests.helpers import (
    admin_tokens,
    age_ride_in_db,
    auth_header,
    db_scalar,
    expire_offers_in_db,
    get_events,
    get_offer,
    get_ride,
    matching_world,
    offer_statuses,
    onboard_driver,
    online_driver,
    request_ride,
    review,
    ride_action,
    rider_session,
    run_tick,
    set_active_ride_in_db,
    set_availability,
)


# --- Who gets offered -----------------------------------------------------------------
def test_nearest_eligible_driver_gets_the_first_offer(client: TestClient) -> None:
    _, rider, (a, pa), (b, _) = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]

    assert offer_statuses(ride_id) == {pa["id"]: "OFFERED"}
    offer = get_offer(client, a)
    assert offer.status_code == 200
    body = offer.json()
    assert body["ride_id"] == ride_id
    assert body["status"] == "OFFERED"
    assert body["distance_to_pickup_km"] == "0.56"
    assert 0 < body["seconds_remaining"] <= 20
    assert get_offer(client, b).status_code == 404  # B was not asked


def test_offer_shows_trip_details_but_no_rider_contact_data(client: TestClient) -> None:
    _, rider, (a, _), _ = matching_world(client)
    request_ride(client, rider)
    response = get_offer(client, a)
    assert response.json()["estimated_fare"] == "195.95"
    assert "rider1@example.com" not in response.text


@pytest.mark.parametrize(
    "case", ["offline", "unapproved", "stale_location", "too_far", "busy", "no_location"]
)
def test_ineligible_drivers_are_never_offered(client: TestClient, case: str) -> None:
    admin = admin_tokens(client)
    rider = rider_session(client, 1)

    if case == "unapproved":
        onboard_driver(client, 1)
    elif case == "offline":
        tokens, _ = online_driver(client, admin, 1)
        assert set_availability(client, tokens, "OFFLINE").status_code == 200
    elif case == "stale_location":
        online_driver(client, admin, 1, age_seconds=3600)
    elif case == "too_far":
        online_driver(client, admin, 1, lat=27.5)  # about 66 km away
    elif case == "busy":
        _, profile = online_driver(client, admin, 1)
        set_active_ride_in_db(profile["id"])
    elif case == "no_location":
        tokens, profile = onboard_driver(client, 1)
        assert review(client, admin, profile["id"]).status_code == 200
        assert set_availability(client, tokens, "ONLINE").status_code == 200

    ride_id = request_ride(client, rider).json()["id"]
    assert offer_statuses(ride_id) == {}
    assert get_ride(client, rider, ride_id).json()["status"] == "REQUESTED"


def test_a_driver_with_a_pending_offer_is_skipped_for_other_rides(client: TestClient) -> None:
    _, rider1, (_, pa), (_, pb) = matching_world(client)
    rider2 = rider_session(client, 2)

    ride1 = request_ride(client, rider1).json()["id"]
    ride2 = request_ride(client, rider2).json()["id"]

    assert offer_statuses(ride1) == {pa["id"]: "OFFERED"}
    assert offer_statuses(ride2) == {pb["id"]: "OFFERED"}  # A is busy deciding, so B gets it


# --- No driver found ---------------------------------------------------------------------
def test_ride_without_drivers_waits_then_expires_after_the_timeout(client: TestClient) -> None:
    admin = admin_tokens(client)
    rider = rider_session(client, 1)
    ride_id = request_ride(client, rider).json()["id"]
    assert get_ride(client, rider, ride_id).json()["status"] == "REQUESTED"

    first = run_tick(client, admin).json()
    assert first["rides_processed"] == 1
    assert first["offers_made"] == 0 and first["rides_expired"] == 0
    assert get_ride(client, rider, ride_id).json()["status"] == "REQUESTED"

    age_ride_in_db(ride_id, 181)
    second = run_tick(client, admin).json()
    assert second["rides_expired"] == 1
    assert get_ride(client, rider, ride_id).json()["status"] == "EXPIRED"

    events = get_events(client, rider, ride_id).json()
    assert [e["event_type"] for e in events] == ["RIDE_REQUESTED", "RIDE_EXPIRED"]
    assert events[-1]["details"]["reason"] == "NO_DRIVER_FOUND"
    assert request_ride(client, rider).status_code == 201  # the rider can try again


def test_a_driver_coming_online_later_picks_up_a_waiting_ride(client: TestClient) -> None:
    admin = admin_tokens(client)
    rider = rider_session(client, 1)
    ride_id = request_ride(client, rider).json()["id"]
    assert offer_statuses(ride_id) == {}

    _, profile = online_driver(client, admin, 1)
    assert run_tick(client, admin).json()["offers_made"] == 1
    assert offer_statuses(ride_id) == {profile["id"]: "OFFERED"}


# --- Accepting -----------------------------------------------------------------------------
def test_accepting_assigns_the_driver_and_the_lifecycle_continues(client: TestClient) -> None:
    _, rider, (a, pa), _ = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]

    response = ride_action(client, a, ride_id, "accept")
    assert response.status_code == 200
    ride = response.json()
    assert ride["status"] == "DRIVER_ASSIGNED"
    assert ride["driver"]["id"] == pa["id"]
    assert ride["assigned_at"] is not None

    assert db_scalar(
        "SELECT active_ride_id FROM driver_profiles WHERE id = :p", p=uuid.UUID(pa["id"])
    ) == uuid.UUID(ride_id)
    assert offer_statuses(ride_id)[pa["id"]] == "ACCEPTED"
    events = get_events(client, rider, ride_id).json()
    assert [e["event_type"] for e in events] == ["RIDE_REQUESTED", "DRIVER_ASSIGNED"]
    assert ride_action(client, a, ride_id, "arrive").status_code == 200  # Phase 5 takes over


def test_accept_is_idempotent(client: TestClient) -> None:
    _, rider, (a, _), _ = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]
    assert ride_action(client, a, ride_id, "accept").status_code == 200
    assert ride_action(client, a, ride_id, "accept").status_code == 200
    events = [e["event_type"] for e in get_events(client, rider, ride_id).json()]
    assert events.count("DRIVER_ASSIGNED") == 1


def test_accept_and_reject_need_an_offer_and_the_driver_role(client: TestClient) -> None:
    _, rider, (a, _), (b, _) = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]

    assert ride_action(client, b, ride_id, "accept").status_code == 404  # never offered to B
    assert ride_action(client, b, ride_id, "reject").status_code == 404
    assert ride_action(client, a, str(uuid.uuid4()), "accept").status_code == 404
    assert ride_action(client, rider, ride_id, "accept").status_code == 403
    assert client.post(f"/api/v1/rides/{ride_id}/accept").status_code == 401


def test_driver_must_be_online_and_free_to_accept(client: TestClient) -> None:
    _, rider, (a, pa), _ = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]

    assert set_availability(client, a, "OFFLINE").status_code == 200
    offline = ride_action(client, a, ride_id, "accept")
    assert offline.status_code == 409
    assert offer_statuses(ride_id)[pa["id"]] == "OFFERED"  # nothing changed

    assert set_availability(client, a, "ONLINE").status_code == 200
    set_active_ride_in_db(pa["id"])
    busy = ride_action(client, a, ride_id, "accept")
    assert busy.status_code == 409
    assert "active ride" in busy.json()["error"]["message"]


# --- Expiry ----------------------------------------------------------------------------------
def test_late_accept_is_refused_and_the_ride_moves_to_the_next_driver(
    client: TestClient,
) -> None:
    _, rider, (a, pa), (b, pb) = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]

    expire_offers_in_db(ride_id)
    late = ride_action(client, a, ride_id, "accept")
    assert late.status_code == 409
    assert late.json()["error"]["code"] == "offer_expired"

    assert offer_statuses(ride_id) == {pa["id"]: "EXPIRED", pb["id"]: "OFFERED"}
    assert get_ride(client, rider, ride_id).json()["status"] == "REQUESTED"
    assert get_offer(client, b).status_code == 200


def test_tick_expires_stale_offers_and_offers_the_next_driver(client: TestClient) -> None:
    admin, rider, (_, pa), (_, pb) = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]

    expire_offers_in_db(ride_id)
    result = run_tick(client, admin).json()
    assert result["offers_expired"] == 1
    assert result["offers_made"] == 1
    assert offer_statuses(ride_id) == {pa["id"]: "EXPIRED", pb["id"]: "OFFERED"}


def test_tick_leaves_a_live_offer_alone(client: TestClient) -> None:
    admin, rider, (_, pa), _ = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]
    result = run_tick(client, admin).json()
    assert result["rides_processed"] == 0
    assert offer_statuses(ride_id) == {pa["id"]: "OFFERED"}


# --- Rejecting ---------------------------------------------------------------------------------
def test_reject_moves_the_ride_to_the_next_driver(client: TestClient) -> None:
    _, rider, (a, pa), (b, pb) = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]

    response = ride_action(client, a, ride_id, "reject")
    assert response.status_code == 200
    assert response.json() == {"ride_id": ride_id, "status": "REJECTED"}
    assert offer_statuses(ride_id) == {pa["id"]: "REJECTED", pb["id"]: "OFFERED"}
    assert get_offer(client, a).status_code == 404
    assert get_offer(client, b).status_code == 200

    assert ride_action(client, a, ride_id, "reject").status_code == 200  # idempotent
    refused = ride_action(client, a, ride_id, "accept")
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "offer_unavailable"


def test_when_every_driver_rejects_the_ride_eventually_expires(client: TestClient) -> None:
    admin, rider, (a, _), (b, _) = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]

    assert ride_action(client, a, ride_id, "reject").status_code == 200
    assert ride_action(client, b, ride_id, "reject").status_code == 200
    assert set(offer_statuses(ride_id).values()) == {"REJECTED"}
    assert get_ride(client, rider, ride_id).json()["status"] == "REQUESTED"  # still waiting

    age_ride_in_db(ride_id, 200)
    assert run_tick(client, admin).json()["rides_expired"] == 1
    assert get_ride(client, rider, ride_id).json()["status"] == "EXPIRED"


# --- Cancellation and release interplay ---------------------------------------------------------
def test_rider_cancel_closes_the_live_offer(client: TestClient) -> None:
    _, rider, (a, pa), _ = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]

    assert ride_action(client, rider, ride_id, "cancel").status_code == 200
    assert offer_statuses(ride_id) == {pa["id"]: "CANCELLED"}
    assert get_offer(client, a).status_code == 404
    refused = ride_action(client, a, ride_id, "accept")
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "offer_unavailable"


def test_driver_release_sends_the_ride_to_the_next_driver(client: TestClient) -> None:
    _, rider, (a, pa), (_, pb) = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]
    assert ride_action(client, a, ride_id, "accept").status_code == 200

    released = ride_action(client, a, ride_id, "cancel", {"reason": "Flat tyre"})
    assert released.status_code == 200
    assert released.json()["status"] == "REQUESTED"

    assert offer_statuses(ride_id) == {pa["id"]: "ACCEPTED", pb["id"]: "OFFERED"}
    ride = get_ride(client, rider, ride_id).json()
    assert ride["status"] == "REQUESTED" and ride["driver"] is None


# --- Visibility and access ----------------------------------------------------------------------
def test_offer_events_are_visible_to_admins_only(client: TestClient) -> None:
    admin, rider, (a, _), _ = matching_world(client)
    ride_id = request_ride(client, rider).json()["id"]
    ride_action(client, a, ride_id, "reject")

    rider_types = [e["event_type"] for e in get_events(client, rider, ride_id).json()]
    assert rider_types == ["RIDE_REQUESTED"]

    admin_types = [e["event_type"] for e in get_events(client, admin, ride_id).json()]
    assert admin_types == ["RIDE_REQUESTED", "DRIVER_OFFERED", "OFFER_REJECTED", "DRIVER_OFFERED"]


def test_offer_endpoint_is_driver_only(client: TestClient, rider_tokens: dict) -> None:
    assert client.get("/api/v1/drivers/me/offer").status_code == 401
    response = client.get(
        "/api/v1/drivers/me/offer", headers=auth_header(rider_tokens["access_token"])
    )
    assert response.status_code == 403


def test_dispatch_tick_is_admin_only(client: TestClient, rider_tokens: dict) -> None:
    url = "/api/v1/admin/dispatch/tick"
    assert client.post(url).status_code == 401
    assert client.post(url, headers=auth_header(rider_tokens["access_token"])).status_code == 403