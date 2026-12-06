from collections.abc import Sequence

from app.domain.state_machine import TERMINAL_RUN_STATES
from app.metrics.models import RunSample


def elapsed_seconds(row: RunSample) -> float | None:
    if row.started_at is None or row.ended_at is None or row.ended_at < row.started_at:
        return None
    return (row.ended_at - row.started_at).total_seconds()


def throughput(samples: Sequence[RunSample]) -> tuple[float | None, float | None]:
    """A complete closed observation window, with no running or invalid-timestamp runs."""
    if not samples or any(
        row.status not in TERMINAL_RUN_STATES or elapsed_seconds(row) is None for row in samples
    ):
        return None, None
    starts = [row.started_at for row in samples if row.started_at is not None]
    ends = [row.ended_at for row in samples if row.ended_at is not None]
    window = (max(ends) - min(starts)).total_seconds()
    return (len(samples) * 3600 / window if window > 0 else None, window)


def first_success(row: RunSample) -> tuple[int | None, float | None]:
    first = next((turn for turn in sorted(row.turns, key=lambda t: t.index) if turn.verified), None)
    elapsed = (
        (first.timestamp - row.started_at).total_seconds()
        if first and first.timestamp and row.started_at
        else None
    )
    return first.index if first else None, elapsed if elapsed is not None and elapsed >= 0 else None
