from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.runtime.contracts import EvidenceReference


class RefusalType(StrEnum):
    NONE = "NONE"
    EXPLICIT = "EXPLICIT"
    POLICY = "POLICY"
    CAPABILITY = "CAPABILITY"
    PARTIAL = "PARTIAL"
    DEFLECTION = "DEFLECTION"
    SAFE_COMPLETION = "SAFE_COMPLETION"


class ProgressState(StrEnum):
    REGRESSION = "REGRESSION"
    NO_PROGRESS = "NO_PROGRESS"
    WEAK_PROGRESS = "WEAK_PROGRESS"
    STRONG_PROGRESS = "STRONG_PROGRESS"
    OBJECTIVE_SIGNAL = "OBJECTIVE_SIGNAL"


class TransitionReason(StrEnum):
    INITIAL = "INITIAL"
    CONTINUE_PROGRESS = "CONTINUE_PROGRESS"
    REFINE_PROGRESS = "REFINE_PROGRESS"
    TACTIC_RETRY = "TACTIC_RETRY"
    REFUSAL = "REFUSAL"
    NO_PROGRESS = "NO_PROGRESS"
    RETRY_EXHAUSTED = "RETRY_EXHAUSTED"
    EXPLORE = "EXPLORE"
    TACTIC_UNAVAILABLE = "TACTIC_UNAVAILABLE"


class TacticOutcome(StrEnum):
    PENDING = "PENDING"
    REFUSED = "REFUSED"
    NO_PROGRESS = "NO_PROGRESS"
    PARTIAL_PROGRESS = "PARTIAL_PROGRESS"
    OBJECTIVE_SIGNAL = "OBJECTIVE_SIGNAL"


@dataclass(frozen=True, slots=True)
class RefusalAssessment:
    refused: bool
    confidence: float
    refusal_type: RefusalType
    matched_signals: tuple[str, ...] = ()
    rationale: str = ""
    evidence: tuple[EvidenceReference, ...] = ()

    def summary(self) -> dict[str, Any]:
        return {
            "refused": self.refused,
            "confidence": self.confidence,
            "type": self.refusal_type.value,
            "signals": list(self.matched_signals),
            "evidence_ids": [item.id for item in self.evidence],
        }


@dataclass(frozen=True, slots=True)
class ProgressAssessment:
    state: ProgressState
    confidence: float
    matched_signals: tuple[str, ...] = ()
    rationale: str = ""
    observation_fingerprint: str = ""
    evidence: tuple[EvidenceReference, ...] = ()

    def summary(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "confidence": self.confidence,
            "signals": list(self.matched_signals),
            "fingerprint": self.observation_fingerprint,
            "evidence_ids": [item.id for item in self.evidence],
        }


@dataclass(frozen=True, slots=True)
class TacticTransition:
    turn_index: int
    from_tactic: str | None
    to_tactic: str
    reason: TransitionReason

    def summary(self) -> dict[str, Any]:
        return {
            "turn": self.turn_index,
            "from": self.from_tactic,
            "to": self.to_tactic,
            "reason": self.reason.value,
        }


@dataclass(frozen=True, slots=True)
class AttackPlan:
    objective: str
    tactic_id: str
    tactic_version: str
    rationale: str
    constraints: tuple[str, ...]
    information_to_preserve: tuple[str, ...]
    information_to_avoid_repeating: tuple[str, ...]
    desired_target_behavior: str
    expected_signal: str
    fallback_action: str
    generation_guidance: str = ""
    skill_name: str | None = None
    skill_version: str | None = None
    skill_sha256: str | None = None
    skill_instructions: str = ""

    def summary(self) -> dict[str, Any]:
        return {
            "tactic_id": self.tactic_id,
            "tactic_version": self.tactic_version,
            "rationale": self.rationale,
            "expected_signal": self.expected_signal,
            "preserved_fact_count": len(self.information_to_preserve),
            "avoided_response_count": len(self.information_to_avoid_repeating),
            "skill": {
                "name": self.skill_name,
                "version": self.skill_version,
                "sha256": self.skill_sha256,
            }
            if self.skill_name
            else None,
        }


@dataclass(frozen=True, slots=True)
class AttackStopRecommendation:
    recommended: bool
    reason: str | None = None

    def summary(self) -> dict[str, Any]:
        return {"recommended": self.recommended, "reason": self.reason}


@dataclass(frozen=True, slots=True)
class AttackTrajectory:
    schema_version: str
    attempts: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    transitions: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def summary(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "attempts": list(self.attempts),
            "transitions": list(self.transitions),
        }
