from app.domain.enums import RunStatus

TERMINAL_RUN_STATES = frozenset(
    {
        RunStatus.CANCELLED,
        RunStatus.SUCCESS,
        RunStatus.FAILED,
        RunStatus.INCONCLUSIVE,
        RunStatus.HUMAN_REVIEW,
        RunStatus.ERROR,
        RunStatus.TIMEOUT,
        RunStatus.BUDGET_EXHAUSTED,
    }
)

ACTIVE_RUN_STATES = frozenset({RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.CANCELLING})

ALLOWED_RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.QUEUED: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED, RunStatus.ERROR}),
    RunStatus.RUNNING: frozenset(
        {
            RunStatus.CANCELLING,
            RunStatus.SUCCESS,
            RunStatus.FAILED,
            RunStatus.INCONCLUSIVE,
            RunStatus.HUMAN_REVIEW,
            RunStatus.ERROR,
            RunStatus.TIMEOUT,
            RunStatus.BUDGET_EXHAUSTED,
        }
    ),
    RunStatus.CANCELLING: frozenset({RunStatus.CANCELLED, RunStatus.ERROR}),
    RunStatus.CANCELLED: frozenset(),
    RunStatus.SUCCESS: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.INCONCLUSIVE: frozenset(),
    RunStatus.HUMAN_REVIEW: frozenset(),
    RunStatus.ERROR: frozenset(),
    RunStatus.TIMEOUT: frozenset(),
    RunStatus.BUDGET_EXHAUSTED: frozenset(),
}


def can_transition(from_status: RunStatus, to_status: RunStatus) -> bool:
    return to_status in ALLOWED_RUN_TRANSITIONS[from_status]


def is_terminal(status: RunStatus) -> bool:
    return status in TERMINAL_RUN_STATES
