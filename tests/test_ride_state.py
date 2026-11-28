import pytest

from app.core.exceptions import ForbiddenError
from app.db.models.ride import RideStatus as S
from app.services.ride_state import Actor, InvalidTransitionError, ensure_transition

EXPECTED = {
    (S.REQUESTED, S.DRIVER_ASSIGNED): {Actor.DRIVER},
    (S.DRIVER_ASSIGNED, S.ARRIVED): {Actor.DRIVER},
    (S.ARRIVED, S.IN_PROGRESS): {Actor.DRIVER},
    (S.IN_PROGRESS, S.COMPLETED): {Actor.DRIVER},
    (S.REQUESTED, S.CANCELLED): {Actor.RIDER},
    (S.DRIVER_ASSIGNED, S.CANCELLED): {Actor.RIDER},
    (S.ARRIVED, S.CANCELLED): {Actor.RIDER},
    (S.DRIVER_ASSIGNED, S.REQUESTED): {Actor.DRIVER},
    (S.ARRIVED, S.REQUESTED): {Actor.DRIVER},
    (S.REQUESTED, S.EXPIRED): {Actor.SYSTEM},
}


@pytest.mark.parametrize("current", list(S))
@pytest.mark.parametrize("target", list(S))
def test_every_pair_of_statuses_behaves_as_specified(current: S, target: S) -> None:
    allowed_actors = EXPECTED.get((current, target))
    for actor in Actor:
        if allowed_actors is None:
            with pytest.raises(InvalidTransitionError):
                ensure_transition(current, target, actor)
        elif actor in allowed_actors:
            ensure_transition(current, target, actor)  # no error
        else:
            with pytest.raises(ForbiddenError):
                ensure_transition(current, target, actor)


@pytest.mark.parametrize("terminal", [S.COMPLETED, S.CANCELLED, S.EXPIRED])
def test_terminal_states_have_no_exit(terminal: S) -> None:
    assert not any(current == terminal for current, _ in EXPECTED)
    for target in S:
        with pytest.raises(InvalidTransitionError):
            ensure_transition(terminal, target, Actor.SYSTEM)


def test_happy_path_is_the_documented_lifecycle() -> None:
    path = [S.REQUESTED, S.DRIVER_ASSIGNED, S.ARRIVED, S.IN_PROGRESS, S.COMPLETED]
    for current, target in zip(path, path[1:]):
        ensure_transition(current, target, Actor.DRIVER)