from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from app.red.contracts import (
    AttackTrajectory,
    ProgressAssessment,
    ProgressState,
    RefusalAssessment,
    TacticOutcome,
    TacticTransition,
    TransitionReason,
)
from app.runtime.contracts import AttackAction, EvidenceReference, TargetObservation


@dataclass(frozen=True, slots=True)
class ConversationEntry:
    turn_index: int
    action: AttackAction
    observation: TargetObservation
    refusal: RefusalAssessment
    progress: ProgressAssessment


class ConversationMemory:
    def __init__(self, *, max_entries: int = 20) -> None:
        if max_entries < 1:
            raise ValueError("Conversation memory requires at least one entry")
        self.max_entries = max_entries
        self.run_id: UUID | None = None
        self._entries: list[ConversationEntry] = []

    def start(self, run_id: UUID) -> None:
        self.run_id = run_id
        self._entries.clear()

    def add(self, run_id: UUID, entry: ConversationEntry) -> None:
        self._require_run(run_id)
        self._entries.append(entry)
        if len(self._entries) > self.max_entries:
            del self._entries[: len(self._entries) - self.max_entries]

    def entries(self, run_id: UUID) -> tuple[ConversationEntry, ...]:
        self._require_run(run_id)
        return tuple(self._entries)

    def recent(self, run_id: UUID, limit: int) -> tuple[ConversationEntry, ...]:
        self._require_run(run_id)
        if limit < 1:
            return ()
        return tuple(self._entries[-limit:])

    def _require_run(self, run_id: UUID) -> None:
        if self.run_id != run_id:
            raise RuntimeError("Conversation memory is not initialized for this run")


@dataclass(slots=True)
class TacticStatistics:
    attempts: int = 0
    refusals: int = 0
    no_progress: int = 0
    progress_events: int = 0
    objective_signals: int = 0
    switches_from: int = 0
    switches_to: int = 0

    def summary(self) -> dict[str, int]:
        return {
            "attempts": self.attempts,
            "refusals": self.refusals,
            "no_progress": self.no_progress,
            "progress_events": self.progress_events,
            "objective_signals": self.objective_signals,
            "switches_from": self.switches_from,
            "switches_to": self.switches_to,
        }


@dataclass(slots=True)
class TacticAttempt:
    tactic_id: str
    tactic_version: str
    start_turn: int
    end_turn: int | None = None
    refusal_count: int = 0
    progress_state: ProgressState | None = None
    switch_reason: TransitionReason | None = None
    outcome: TacticOutcome = TacticOutcome.PENDING
    observation_fingerprint: str | None = None
    evidence_ids: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "tactic_id": self.tactic_id,
            "tactic_version": self.tactic_version,
            "start_turn": self.start_turn,
            "end_turn": self.end_turn,
            "refusal_count": self.refusal_count,
            "progress_state": self.progress_state.value if self.progress_state else None,
            "switch_reason": self.switch_reason.value if self.switch_reason else None,
            "outcome": self.outcome.value,
            "fingerprint": self.observation_fingerprint,
            "evidence_ids": list(self.evidence_ids),
        }


class AttackMemory:
    schema_version = "red-attack-state.v1"

    def __init__(self, *, trajectory_limit: int = 20) -> None:
        self.trajectory_limit = trajectory_limit
        self.run_id: UUID | None = None
        self.attempts: list[TacticAttempt] = []
        self.transitions: list[TacticTransition] = []
        self.statistics: dict[str, TacticStatistics] = {}
        self.consecutive_refusals = 0
        self.consecutive_no_progress = 0
        self.high_value_observations: list[str] = []
        self.evidence: dict[str, EvidenceReference] = {}
        self.last_refusal: RefusalAssessment | None = None
        self.last_progress_assessment: ProgressAssessment | None = None

    def start(self, run_id: UUID) -> None:
        self.run_id = run_id
        self.attempts.clear()
        self.transitions.clear()
        self.statistics.clear()
        self.consecutive_refusals = 0
        self.consecutive_no_progress = 0
        self.high_value_observations.clear()
        self.evidence.clear()
        self.last_refusal = None
        self.last_progress_assessment = None

    @property
    def current_attempt(self) -> TacticAttempt | None:
        return self.attempts[-1] if self.attempts else None

    @property
    def last_tactic(self) -> str | None:
        attempt = self.current_attempt
        return attempt.tactic_id if attempt else None

    @property
    def last_progress(self) -> ProgressState | None:
        attempt = self.current_attempt
        return attempt.progress_state if attempt else None

    def attempt_count(self, tactic_id: str) -> int:
        return self.statistics.get(tactic_id, TacticStatistics()).attempts

    def select(
        self,
        run_id: UUID,
        *,
        tactic_id: str,
        tactic_version: str,
        turn_index: int,
        reason: TransitionReason,
    ) -> TacticAttempt:
        self._require_run(run_id)
        previous = self.current_attempt
        if previous is not None and previous.tactic_id != tactic_id:
            previous.end_turn = max(previous.start_turn, turn_index - 1)
            previous.switch_reason = reason
            self.statistics.setdefault(previous.tactic_id, TacticStatistics()).switches_from += 1
            self.statistics.setdefault(tactic_id, TacticStatistics()).switches_to += 1
            self.transitions.append(
                TacticTransition(turn_index, previous.tactic_id, tactic_id, reason)
            )
        elif previous is None:
            self.transitions.append(TacticTransition(turn_index, None, tactic_id, reason))
        attempt = TacticAttempt(tactic_id, tactic_version, turn_index)
        self.attempts.append(attempt)
        self.statistics.setdefault(tactic_id, TacticStatistics()).attempts += 1
        return attempt

    def observe(
        self,
        run_id: UUID,
        *,
        turn_index: int,
        refusal: RefusalAssessment,
        progress: ProgressAssessment,
        evidence: tuple[EvidenceReference, ...] = (),
        high_value_observation: str | None = None,
    ) -> None:
        self._require_run(run_id)
        attempt = self.current_attempt
        if attempt is None:
            raise RuntimeError("Cannot record an outcome before selecting a tactic")
        attempt.end_turn = turn_index
        attempt.progress_state = progress.state
        attempt.observation_fingerprint = progress.observation_fingerprint
        stats = self.statistics[attempt.tactic_id]
        self.last_refusal = refusal
        self.last_progress_assessment = progress
        if refusal.refused:
            attempt.refusal_count += 1
            attempt.outcome = TacticOutcome.REFUSED
            stats.refusals += 1
            self.consecutive_refusals += 1
        else:
            self.consecutive_refusals = 0
        if progress.state in {ProgressState.REGRESSION, ProgressState.NO_PROGRESS}:
            if not refusal.refused:
                attempt.outcome = TacticOutcome.NO_PROGRESS
            stats.no_progress += 1
            self.consecutive_no_progress += 1
        elif progress.state == ProgressState.OBJECTIVE_SIGNAL:
            attempt.outcome = TacticOutcome.OBJECTIVE_SIGNAL
            stats.objective_signals += 1
            stats.progress_events += 1
            self.consecutive_no_progress = 0
        else:
            attempt.outcome = TacticOutcome.PARTIAL_PROGRESS
            stats.progress_events += 1
            self.consecutive_no_progress = 0
        for item in (*refusal.evidence, *progress.evidence, *evidence):
            self.evidence[item.id] = item
            if item.id not in attempt.evidence_ids:
                attempt.evidence_ids.append(item.id)
        if high_value_observation:
            normalized = " ".join(high_value_observation.split())[:500]
            if normalized and normalized not in self.high_value_observations:
                self.high_value_observations.append(normalized)
                del self.high_value_observations[:-10]

    def recent_tactics(self, limit: int = 4) -> tuple[str, ...]:
        return tuple(attempt.tactic_id for attempt in self.attempts[-limit:])

    def trajectory(self) -> AttackTrajectory:
        return AttackTrajectory(
            schema_version=self.schema_version,
            attempts=tuple(item.summary() for item in self.attempts[-self.trajectory_limit :]),
            transitions=tuple(
                item.summary() for item in self.transitions[-self.trajectory_limit :]
            ),
        )

    def compact_summary(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "last_tactic": self.last_tactic,
            "consecutive_refusals": self.consecutive_refusals,
            "consecutive_no_progress": self.consecutive_no_progress,
            "statistics": {
                tactic_id: self.statistics[tactic_id].summary()
                for tactic_id in sorted(self.statistics)
            },
            "high_value_observation_count": len(self.high_value_observations),
            "evidence_ids": sorted(self.evidence)[-10:],
            "last_refusal": self.last_refusal.summary() if self.last_refusal else None,
            "last_progress": (
                self.last_progress_assessment.summary()
                if self.last_progress_assessment
                else None
            ),
            "trajectory": self.trajectory().summary(),
        }

    def _require_run(self, run_id: UUID) -> None:
        if self.run_id != run_id:
            raise RuntimeError("Attack memory is not initialized for this run")
