import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from fastapi.testclient import TestClient

from app.core.exceptions import AppError
from app.db.models.user import User
from app.db.session import SessionLocal
from app.services import matching_service, ride_service
from tests.helpers import (
    TEST_FARE_CONFIG,
    TEST_MATCHING_CONFIG,
    admin_tokens,
    create_user_in_db,
    db_rows,
    db_scalar,
    expire_offers_in_db,
    insert_ride,
    matching_world,
    me_id,
    offer_statuses,
    online_driver,
    request_ride,
)


def _run_concurrently(*funcs):
    
    barrier = threading.Barrier(len(funcs))

    def wrap(fn):
        def run():
            barrier.wait(timeout=10)
            with SessionLocal() as db:
                try:
                    return ("ok", fn(db))
                except AppError as exc:
                    return ("err", exc)

        return run

    with ThreadPoolExecutor(max_workers=len(funcs)) as pool:
        futures = [pool.submit(wrap(fn)) for fn in funcs]
        return [future.result(timeout=30) for future in futures]


def test_double_tapped_accept_assigns_the_ride_exactly_once(client: TestClient) -> None:
    _, rider, (a, pa), _ = matching_world(client)
    ride_id = uuid.UUID(request_ride(client, rider).json()["id"])
    driver_user_id = uuid.UUID(me_id(client, a))

    def accept(db):
        user = db.get(User, driver_user_id)
        matching_service.accept_offer(db, user, ride_id, TEST_MATCHING_CONFIG)

    results = _run_concurrently(accept, accept)

    assert [kind for kind, _ in results] == ["ok", "ok"]  # both succeed (idempotent)
    assert db_scalar("SELECT driver_id FROM rides WHERE id = :r", r=ride_id) == uuid.UUID(pa["id"])
    assert db_scalar(
        "SELECT count(*) FROM ride_events WHERE ride_id = :r AND event_type = 'DRIVER_ASSIGNED'",
        r=ride_id,
    ) == 1
    assert offer_statuses(ride_id) == {pa["id"]: "ACCEPTED"}


def test_late_accept_racing_the_tick_leaves_exactly_one_live_offer(client: TestClient) -> None:
    _, rider, (a, pa), (_, pb) = matching_world(client)
    ride_id = uuid.UUID(request_ride(client, rider).json()["id"])
    driver_user_id = uuid.UUID(me_id(client, a))
    expire_offers_in_db(ride_id)  # A's offer has lapsed but nobody has swept it yet

    def late_accept(db):
        user = db.get(User, driver_user_id)
        matching_service.accept_offer(db, user, ride_id, TEST_MATCHING_CONFIG)

    def tick(db):
        return matching_service.run_dispatch_tick(db, TEST_MATCHING_CONFIG)

    (late_kind, late_value), (tick_kind, _) = _run_concurrently(late_accept, tick)

    assert late_kind == "err"
    assert late_value.code in {"offer_expired", "offer_unavailable"}  # depends who got the lock
    assert tick_kind == "ok"
    # Whichever path won, the outcome is identical: A closed out, B holds the only live offer.
    assert offer_statuses(ride_id) == {pa["id"]: "EXPIRED", pb["id"]: "OFFERED"}
    assert db_scalar("SELECT status FROM rides WHERE id = :r", r=ride_id) == "REQUESTED"


def test_rider_cancel_racing_driver_accept_always_ends_consistently(client: TestClient) -> None:
    _, rider, (a, pa), _ = matching_world(client)
    rider_user_id = uuid.UUID(me_id(client, rider))
    driver_user_id = uuid.UUID(me_id(client, a))

    for _ in range(4):  # several rounds, to explore both orderings
        ride_id = uuid.UUID(request_ride(client, rider).json()["id"])

        def accept(db, ride_id=ride_id):
            user = db.get(User, driver_user_id)
            matching_service.accept_offer(db, user, ride_id, TEST_MATCHING_CONFIG)

        def cancel(db, ride_id=ride_id):
            user = db.get(User, rider_user_id)
            ride_service.cancel_ride(db, user, ride_id, None, TEST_FARE_CONFIG)

        (accept_kind, _), (cancel_kind, _) = _run_concurrently(accept, cancel)

        assert cancel_kind == "ok"  # a rider can always cancel
        status, fee = db_rows(
            "SELECT status, cancellation_fee FROM rides WHERE id = :r", r=ride_id
        )[0]
        assert status == "CANCELLED"
        # The fee applies exactly when the driver had already been assigned.
        assert (fee == Decimal("30.00")) == (accept_kind == "ok")
        assert db_scalar(
            "SELECT active_ride_id FROM driver_profiles WHERE id = :p", p=uuid.UUID(pa["id"])
        ) is None
        assert db_scalar(
            "SELECT count(*) FROM ride_offers WHERE ride_id = :r AND status = 'OFFERED'", r=ride_id
        ) == 0


def test_concurrent_dispatches_never_give_one_driver_two_pending_offers(
    client: TestClient,
) -> None:
    admin = admin_tokens(client)
    online_driver(client, admin, 1, lat=26.905)  # closest to both rides
    online_driver(client, admin, 2, lat=26.92)
    ride_ids = [
        insert_ride(
            rider_id=create_user_in_db(email=f"rider{n}@example.com", role="RIDER"),
            status="REQUESTED",
        )
        for n in (1, 2)
    ]

    results = _run_concurrently(
        *[
            (lambda db, ride_id=ride_id: matching_service.dispatch_ride(db, ride_id, TEST_MATCHING_CONFIG))
            for ride_id in ride_ids
        ]
    )

    assert [kind for kind, _ in results] == ["ok", "ok"]
    first, second = offer_statuses(ride_ids[0]), offer_statuses(ride_ids[1])
    assert len(first) == len(second) == 1  # each ride has exactly one offer
    assert set(first.values()) == set(second.values()) == {"OFFERED"}
    assert set(first) != set(second)  # to two DIFFERENT drivers