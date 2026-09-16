import pytest

from app.domain.enums import RunStatus
from app.domain.state_machine import ALLOWED_RUN_TRANSITIONS, TERMINAL_RUN_STATES, can_transition


@pytest.mark.parametrize(
    ("source", "target"),
    [(source, target) for source, targets in ALLOWED_RUN_TRANSITIONS.items() for target in targets],
)
def test_all_declared_transitions_are_allowed(source: RunStatus, target: RunStatus) -> None:
    assert can_transition(source, target)


@pytest.mark.parametrize("terminal", sorted(TERMINAL_RUN_STATES, key=str))
def test_terminal_states_are_immutable(terminal: RunStatus) -> None:
    assert ALLOWED_RUN_TRANSITIONS[terminal] == frozenset()
    assert not can_transition(terminal, RunStatus.RUNNING)


def test_representative_forbidden_transitions() -> None:
    assert not can_transition(RunStatus.QUEUED, RunStatus.SUCCESS)
    assert not can_transition(RunStatus.CANCELLING, RunStatus.SUCCESS)
    assert not can_transition(RunStatus.RUNNING, RunStatus.CANCELLED)
