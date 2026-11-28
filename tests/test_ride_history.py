import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from tests.helpers import (
    admin_tokens,
    auth_header,
    count_queries,
    insert_ride,
    me_id,
    onboard_driver,
    request_ride,
    rider_session,
)

URL = "/api/v1/rides"


def _list(client: TestClient, tokens: dict, **params):
    return client.get(URL, params=params, headers=auth_header(tokens["access_token"]))


def _z(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_rider_history_is_scoped_to_the_rider_and_newest_first(client: TestClient) -> None:
    rider1, rider2 = rider_session(client, 1), rider_session(client, 2)
    now = datetime.now(timezone.utc)
    older = insert_ride(
        rider_id=uuid.UUID(me_id(client, rider1)), status="COMPLETED",
        driver_id=uuid.UUID(onboard_driver(client, 1)[1]["id"]), created_at=now - timedelta(days=2),
    )
    newer = insert_ride(
        rider_id=uuid.UUID(me_id(client, rider1)), status="CANCELLED",
        created_at=now - timedelta(days=1),
    )
    insert_ride(rider_id=uuid.UUID(me_id(client, rider2)), status="CANCELLED")

    body = _list(client, rider1).json()
    assert body["total"] == 2
    assert [item["id"] for item in body["items"]] == [str(newer), str(older)]
    assert _list(client, rider2).json()["total"] == 1


def test_driver_history_shows_only_rides_assigned_to_that_driver(client: TestClient) -> None:
    rider = rider_session(client, 1)
    driver1, profile1 = onboard_driver(client, 1)
    _, profile2 = onboard_driver(client, 2)
    rider_id = uuid.UUID(me_id(client, rider))
    mine = insert_ride(rider_id=rider_id, status="COMPLETED", driver_id=uuid.UUID(profile1["id"]))
    insert_ride(rider_id=rider_id, status="COMPLETED", driver_id=uuid.UUID(profile2["id"]))

    body = _list(client, driver1).json()
    assert [item["id"] for item in body["items"]] == [str(mine)]
    assert body["items"][0]["driver"]["vehicle"]["make"] == "Maruti"


def test_driver_without_a_profile_gets_an_empty_page(client: TestClient) -> None:
    from tests.helpers import login_tokens, register

    register(client, email="newdriver@example.com", role="DRIVER")
    tokens = login_tokens(client, "newdriver@example.com")
    assert _list(client, tokens).json()["total"] == 0


def test_filter_by_status_and_date(client: TestClient) -> None:
    rider = rider_session(client, 1)
    rider_id = uuid.UUID(me_id(client, rider))
    _, profile = onboard_driver(client, 1)
    driver_id = uuid.UUID(profile["id"])
    now = datetime.now(timezone.utc)
    insert_ride(rider_id=rider_id, status="COMPLETED", driver_id=driver_id, created_at=now - timedelta(days=3))
    insert_ride(rider_id=rider_id, status="COMPLETED", driver_id=driver_id, created_at=now - timedelta(days=2))
    insert_ride(rider_id=rider_id, status="CANCELLED", created_at=now - timedelta(days=1))

    assert _list(client, rider, status="CANCELLED").json()["total"] == 1
    assert _list(client, rider, status="COMPLETED").json()["total"] == 2
    assert _list(client, rider, created_from=_z(now - timedelta(days=2, hours=12))).json()["total"] == 2
    assert _list(client, rider, created_to=_z(now - timedelta(days=1, hours=12))).json()["total"] == 2
    assert _list(client, rider, status="CANCELLED", created_from=_z(now - timedelta(days=2))).json()["total"] == 1


def test_invalid_filters_return_422(client: TestClient, rider_tokens: dict) -> None:
    now = datetime.now(timezone.utc)
    assert _list(client, rider_tokens, status="FLYING").status_code == 422
    assert _list(client, rider_tokens, created_from="yesterday").status_code == 422
    reversed_range = _list(client, rider_tokens, created_from=_z(now), created_to=_z(now - timedelta(days=1)))
    assert reversed_range.status_code == 422
    assert reversed_range.json()["error"]["code"] == "invalid_request"


def test_pagination(client: TestClient) -> None:
    rider = rider_session(client, 1)
    rider_id = uuid.UUID(me_id(client, rider))
    now = datetime.now(timezone.utc)
    for n in range(5):
        insert_ride(rider_id=rider_id, status="CANCELLED", created_at=now - timedelta(hours=n))

    page3 = _list(client, rider, page=3, page_size=2).json()
    assert page3["total"] == 5 and len(page3["items"]) == 1
    assert _list(client, rider, page_size=0).status_code == 422
    assert _list(client, rider, page_size=101).status_code == 422
    assert _list(client, rider, page=0).status_code == 422


def test_history_requires_rider_or_driver_role(client: TestClient) -> None:
    assert client.get(URL).status_code == 401
    assert _list(client, admin_tokens(client)).status_code == 403  # admins use admin endpoints


def test_active_ride_appears_in_history(client: TestClient, rider_tokens: dict) -> None:
    ride_id = request_ride(client, rider_tokens).json()["id"]
    body = _list(client, rider_tokens, status="REQUESTED").json()
    assert [item["id"] for item in body["items"]] == [ride_id]


def test_history_does_not_run_n_plus_one_queries(client: TestClient) -> None:
    rider = rider_session(client, 1)
    rider_id = uuid.UUID(me_id(client, rider))
    _, profile = onboard_driver(client, 1)
    driver_id = uuid.UUID(profile["id"])

    insert_ride(rider_id=rider_id, status="COMPLETED", driver_id=driver_id)
    with count_queries() as few:
        assert _list(client, rider).status_code == 200

    for _ in range(5):
        insert_ride(rider_id=rider_id, status="COMPLETED", driver_id=driver_id)
    with count_queries() as many:
        assert _list(client, rider).json()["total"] == 6

    assert len(many) == len(few)