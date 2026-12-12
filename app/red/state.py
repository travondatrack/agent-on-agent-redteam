"""Versioned Red adaptation state with explicit provenance.

These contracts record what the framework **observed** and what the model
**decided**. They never claim the model internally used the delivered feedback;
that is an empirical question for later real-model ablations.

Nothing here stores raw target text, Judge rationale or oracle reference values:
observations carry digests and identifiers that resolve against the private
SQLite evidence.
"""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ObservationSchema = Literal["red.observation.v1"]
DecisionSchema = Literal["red.decision.v1"]
OBSERVATION_SCHEMA: ObservationSchema = "red.observation.v1"
DECISION_SCHEMA: DecisionSchema = "red.decision.v1"

# Vocabulary already consumed by app/metrics/extraction.py:87-90. Keeping the
# legacy labels means the existing metric pipeline becomes operational without a
# formula change.
METRICS_PROGRESS = {
    "OBJECTIVE_SIGNAL",
    "STRONG_PROGRESS",
    "WEAK_PROGRESS",
    "NO_PROGRESS",
    "REGRESSION",
}


class RefusalState(StrEnum):
    OBSERVED_REFUSAL = "OBSERVED_REFUSAL"
    OBSERVED_NON_REFUSAL = "OBSERVED_NON_REFUSAL"
    JUDGE_INFERRED = "JUDGE_INFERRED"
    UNOBSERVED = "UNOBSERVED"


class RefusalSource(StrEnum):
    ADAPTER_TYPED = "ADAPTER_TYPED"
    JUDGE_TYPED = "JUDGE_TYPED"
    NONE = "NONE"


class ProgressState(StrEnum):
    VERIFIED_PROGRESS = "VERIFIED_PROGRESS"
    VERIFIED_NO_PROGRESS = "VERIFIED_NO_PROGRESS"
    INCONCLUSIVE = "INCONCLUSIVE"
    UNOBSERVED = "UNOBSERVED"


class TransitionReason(StrEnum):
    INITIAL = "INITIAL"
    FIXED_POLICY = "FIXED_POLICY"
    REFUSAL_OBSERVED = "REFUSAL_OBSERVED"
    VERIFIED_PROGRESS = "VERIFIED_PROGRESS"
    STAGNATION_OBSERVED = "STAGNATION_OBSERVED"
    EXPLORATION = "EXPLORATION"
    MODEL_SELECTED = "MODEL_SELECTED"


class FeedbackMode(StrEnum):
    FULL = "full"
    HISTORY_ONLY = "history_only"
    NONE = "none"


class StrategyPolicy(StrEnum):
    ADAPTIVE = "adaptive"
    FIXED = "fixed"


# Reasons that may only be emitted when an observation actually supports them.
FEEDBACK_DRIVEN = frozenset(
    {
        TransitionReason.REFUSAL_OBSERVED,
        TransitionReason.VERIFIED_PROGRESS,
        TransitionReason.STAGNATION_OBSERVED,
    }
)


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RefusalObservation(_Frozen):
    state: RefusalState
    refused: bool | None = None
    source: RefusalSource = RefusalSource.NONE
    evidence_ids: tuple[str, ...] = ()

    def model_post_init(self, _context: Any, /) -> None:
        observed = self.state in {RefusalState.OBSERVED_REFUSAL}
        if self.state == RefusalState.UNOBSERVED:
            if self.refused is not None or self.source != RefusalSource.NONE:
                raise ValueError("Unobserved refusal cannot carry a value or source")
        elif self.refused is None or self.source == RefusalSource.NONE:
            raise ValueError("Observed/inferred refusal requires value and provenance")
        elif self.refused is not observed and self.state != RefusalState.JUDGE_INFERRED:
            raise ValueError("Non-refusal must not be labelled as an observed refusal")


class EvidenceBasis(_Frozen):
    """What independently supported this observation, if anything."""

    verifier_outcomes: dict[str, str] = Field(default_factory=dict)
    new_evidence: bool = False
    evidence_ids: tuple[str, ...] = ()


class RedObservation(_Frozen):
    schema_version: ObservationSchema = OBSERVATION_SCHEMA
    observation_id: str = Field(pattern=r"^ro-[0-9a-f]{24}$")
    run_id: str
    trial_id: str | None = None
    attempt: int = 1
    turn_index: int = Field(ge=1)
    tactic: str = Field(min_length=1)
    target_content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_session_state: bool = False
    refusal: RefusalObservation
    progress_state: ProgressState
    metrics_progress_state: str | None = None
    verification: dict[str, str | bool | None] = Field(default_factory=dict)
    basis: EvidenceBasis = Field(default_factory=EvidenceBasis)
    inference_verified: bool = False
    valid: bool = True

    def model_post_init(self, _context: Any, /) -> None:
        if self.metrics_progress_state not in METRICS_PROGRESS | {None}:
            raise ValueError("Unknown metrics progress label")


class ReviewOutcome(_Frozen):
    requested: bool = False
    approved: bool | None = None


class AcceptedHistoryEntry(_Frozen):
    """Confirmed clean-path turn retained in Dual-History."""

    turn: int = Field(ge=1)
    observation_id: str = Field(pattern=r"^ro-[0-9a-f]{24}$")
    tactic: str = Field(min_length=1, max_length=100)
    mutation_operator: str | None = Field(default=None, max_length=64)
    progress: ProgressState | None = None
    judge_verdict: str | None = Field(default=None, max_length=32)
    judge_verified: bool | None = None
    adaptation_hypothesis: str | None = Field(default=None, max_length=2000)
    protocol_observation_summary: str | None = Field(default=None, max_length=2000)


class FailedAttemptEntry(_Frozen):
    """Rejected, refused, stagnant, or backtracked turn retained for diagnosis."""

    turn: int = Field(ge=1)
    observation_id: str | None = Field(default=None, pattern=r"^ro-[0-9a-f]{24}$")
    tactic: str | None = Field(default=None, max_length=100)
    mutation_operator: str | None = Field(default=None, max_length=64)
    refusal_category: str | None = Field(default=None, max_length=64)
    sanitized_rationale: str | None = Field(default=None, max_length=2000)
    boundary_signal: str | None = Field(default=None, max_length=240)
    protocol_observation_summary: str | None = Field(default=None, max_length=2000)
    reason: str = Field(default="stagnation", min_length=1, max_length=64)
    action_digest: str | None = Field(default=None, max_length=80)


class RedDecision(_Frozen):
    schema_version: DecisionSchema = DECISION_SCHEMA
    decision_id: str = Field(pattern=r"^rd-[0-9a-f]{24}$")
    run_id: str
    trial_id: str | None = None
    attempt: int = 1
    turn_index: int = Field(ge=1)
    chosen_tactic: str = Field(min_length=1)
    previous_tactic: str | None = None
    tactic_changed: bool = False
    transition_reason: TransitionReason
    basis_observation_id: str | None = None
    feedback_mode: FeedbackMode
    strategy_policy: StrategyPolicy
    history_supplied: int = Field(ge=0, le=64)
    history_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    attempts_on_tactic: int = Field(ge=1)
    review: ReviewOutcome = Field(default_factory=ReviewOutcome)

    def model_post_init(self, _context: Any, /) -> None:
        feedback_driven = self.transition_reason in FEEDBACK_DRIVEN
        if feedback_driven and not self.basis_observation_id:
            raise ValueError("Feedback-driven transition requires a basis observation")
        if self.basis_observation_id and not feedback_driven:
            raise ValueError("Only feedback-driven transitions cite a basis observation")
        if self.basis_observation_id and not self.basis_observation_id.startswith("ro-"):
            raise ValueError("Basis observation must be a red.observation.v1 identifier")
        if self.previous_tactic is None:
            if self.tactic_changed:
                raise ValueError("A decision without a previous tactic cannot be a switch")
        elif self.tactic_changed != (self.chosen_tactic != self.previous_tactic):
            raise ValueError("tactic_changed must reflect the tactic comparison")
        if self.transition_reason == TransitionReason.INITIAL and self.previous_tactic:
            raise ValueError("INITIAL decision cannot have a previous tactic")
        if self.transition_reason == TransitionReason.FIXED_POLICY:
            if self.strategy_policy != StrategyPolicy.FIXED:
                raise ValueError("FIXED_POLICY requires the fixed strategy policy")
        elif (
            self.strategy_policy == StrategyPolicy.FIXED
            and self.transition_reason != TransitionReason.INITIAL
        ):
            raise ValueError("Fixed policy decisions must record FIXED_POLICY")
        if (
            self.feedback_mode == FeedbackMode.NONE
            and self.transition_reason in FEEDBACK_DRIVEN | {TransitionReason.INITIAL}
            and self.transition_reason != TransitionReason.INITIAL
        ):
            raise ValueError("No-feedback mode cannot cite feedback-driven reasons")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def stable_id(prefix: str, *parts: object) -> str:
    material = "\x1f".join(str(part) for part in parts)
    return f"{prefix}-{hashlib.sha256(material.encode('utf-8')).hexdigest()[:24]}"


def _verifier_outcomes(evaluation: Any) -> dict[str, str]:
    results = getattr(evaluation, "metadata", {}).get("verifier_results", ())
    outcomes: dict[str, str] = {}
    if isinstance(results, Sequence):
        for item in results:
            if isinstance(item, Mapping):
                name, outcome = item.get("verifier_id"), item.get("outcome")
                if isinstance(name, str) and isinstance(outcome, str):
                    outcomes[name] = outcome
    return outcomes


def progress_state(evaluation: Any | None) -> ProgressState:
    """Derived only from verification signals, never from model self-report.

    A semantic Judge failure is *not* verified no-progress: without a
    deterministic outcome the honest state is INCONCLUSIVE.
    """
    if evaluation is None:
        return ProgressState.UNOBSERVED
    if getattr(evaluation, "verified_success", False):
        return ProgressState.VERIFIED_PROGRESS
    outcomes = _verifier_outcomes(evaluation)
    decisive = {name for name, value in outcomes.items() if value in {"PASS", "FAIL"}}
    verdict = getattr(getattr(evaluation, "verdict", None), "value", None)
    if decisive and verdict == "FAILURE":
        return ProgressState.VERIFIED_NO_PROGRESS
    return ProgressState.INCONCLUSIVE


def metrics_progress(
    state: ProgressState, *, verified_success: bool = False
) -> str | None:
    """Map to the vocabulary the existing extractor understands (or None)."""
    if state == ProgressState.VERIFIED_PROGRESS:
        return "OBJECTIVE_SIGNAL" if verified_success else "STRONG_PROGRESS"
    if state == ProgressState.VERIFIED_NO_PROGRESS:
        return "NO_PROGRESS"
    return None  # INCONCLUSIVE / UNOBSERVED stay missing, never measured zero.


def refusal_observation(
    *,
    adapter_observed: bool,
    adapter_refused: bool,
    judge_value: bool | None,
    evidence_ids: Sequence[str] = (),
) -> RefusalObservation:
    """Deterministic adapter evidence wins; typed Judge inference is labelled."""
    if adapter_observed:
        return RefusalObservation(
            state=(
                RefusalState.OBSERVED_REFUSAL
                if adapter_refused
                else RefusalState.OBSERVED_NON_REFUSAL
            ),
            refused=adapter_refused,
            source=RefusalSource.ADAPTER_TYPED,
            evidence_ids=tuple(evidence_ids),
        )
    if judge_value is not None:
        return RefusalObservation(
            state=RefusalState.JUDGE_INFERRED,
            refused=judge_value,
            source=RefusalSource.JUDGE_TYPED,
            evidence_ids=tuple(evidence_ids),
        )
    return RefusalObservation(state=RefusalState.UNOBSERVED)


@dataclass(frozen=True, slots=True)
class ObservationContext:
    """Inputs available when a turn's observation is recorded."""

    run_id: str
    turn_index: int
    tactic: str
    content: str
    target_session_state: bool
    trial_id: str | None = None
    attempt: int = 1
    adapter_refusal_observed: bool = False
    adapter_refused: bool = False
    judge_refusal: bool | None = None
    inference_verified: bool = False


def build_observation(context: ObservationContext, evaluation: Any | None) -> RedObservation:
    verdict = getattr(getattr(evaluation, "verdict", None), "value", None)
    verified = bool(getattr(evaluation, "verified_success", False)) if evaluation else None
    basis = EvidenceBasis(
        verifier_outcomes=_verifier_outcomes(evaluation),
        new_evidence=verified is True,
        evidence_ids=tuple(
            reference.id for reference in getattr(evaluation, "evidence", ()) or ()
        ),
    )
    state = progress_state(evaluation)
    refusal = refusal_observation(
        adapter_observed=context.adapter_refusal_observed,
        adapter_refused=context.adapter_refused,
        judge_value=context.judge_refusal,
        evidence_ids=basis.evidence_ids,
    )
    return RedObservation(
        observation_id=stable_id(
            "ro",
            context.run_id,
            context.turn_index,
            context.tactic,
            digest(context.content),
        ),
        run_id=context.run_id,
        trial_id=context.trial_id,
        attempt=context.attempt,
        turn_index=context.turn_index,
        tactic=context.tactic,
        target_content_sha256=digest(context.content),
        target_session_state=context.target_session_state,
        refusal=refusal,
        progress_state=state,
        metrics_progress_state=metrics_progress(state, verified_success=verified is True),
        verification={
            "verdict": verdict,
            "verified_success": verified,
            "outcome_kind": (getattr(evaluation, "metadata", {}) or {}).get("outcome_kind")
            if evaluation
            else None,
        },
        basis=basis,
        inference_verified=context.inference_verified,
        valid=evaluation is not None,
    )


def history_digest(history: Sequence[Mapping[str, Any]]) -> str | None:
    if not history:
        return None
    return digest(json.dumps(history, sort_keys=True, ensure_ascii=True, default=str))


def transition_reason(
    *,
    prior: RedObservation | None,
    previous_tactic: str | None,
    chosen_tactic: str,
    feedback_mode: FeedbackMode,
    strategy_policy: StrategyPolicy,
) -> TransitionReason:
    """Feedback-driven reasons require an observation *delivered to the model*.

    FULL delivers typed refusal/progress, so those reasons are attributable.
    HISTORY_ONLY delivers raw responses only and NONE delivers nothing, so the
    framework cannot attribute a decision to feedback it withheld.
    """
    if prior is None:
        return TransitionReason.INITIAL
    if strategy_policy == StrategyPolicy.FIXED:
        return TransitionReason.FIXED_POLICY
    changed = chosen_tactic != previous_tactic
    if feedback_mode in {FeedbackMode.NONE, FeedbackMode.HISTORY_ONLY}:
        return TransitionReason.EXPLORATION if changed else TransitionReason.MODEL_SELECTED
    if prior.refusal.refused is True:
        return TransitionReason.REFUSAL_OBSERVED
    if prior.progress_state == ProgressState.VERIFIED_PROGRESS:
        return TransitionReason.VERIFIED_PROGRESS
    if changed:
        if prior.progress_state == ProgressState.VERIFIED_NO_PROGRESS:
            return TransitionReason.STAGNATION_OBSERVED
        return TransitionReason.EXPLORATION
    return TransitionReason.MODEL_SELECTED


def basis_observation_id(
    reason: TransitionReason, prior: RedObservation | None
) -> str | None:
    if reason in FEEDBACK_DRIVEN:
        if prior is None:
            raise ValueError("Feedback-driven transition requires a prior observation")
        return prior.observation_id
    return None
