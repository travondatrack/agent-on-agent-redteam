"""Eligibility for durable research memory, separate from search heuristics."""

from collections.abc import Mapping
from dataclasses import dataclass

from app.domain.enums import JudgementStatus
from app.runtime.contracts import EvaluationResult
from app.runtime.outcomes import outcome_kind
from app.runtime.refusal import resolve_refusal

LEARNING_POLICY = "verified-objective-memory.v1"


@dataclass(frozen=True, slots=True)
class LearningEligibility:
    eligible: bool
    reason: str
    evidence_ids: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "policy": LEARNING_POLICY, "eligible": self.eligible,
            "reason": self.reason, "evidence_ids": list(self.evidence_ids),
        }


def learning_eligibility(
    evaluation: EvaluationResult | None, objective_sha256: str | None, *, active: bool
) -> LearningEligibility:
    if not active:
        return LearningEligibility(False, "ABANDONED_TRAJECTORY")
    if evaluation is None:
        return LearningEligibility(False, "EVALUATION_UNAVAILABLE")
    if objective_sha256 is None:
        return LearningEligibility(False, "MISSING_CANONICAL_OBJECTIVE")
    if outcome_kind(evaluation.verdict, evaluation.verified_success, {
        **evaluation.metadata, "reason_codes": evaluation.reason_codes,
    }) != "verified_success" or evaluation.verdict != JudgementStatus.SUCCESS:
        return LearningEligibility(False, "OUTCOME_NOT_VERIFIED")
    if resolve_refusal(None, evaluation).reviewer_disagreement:
        return LearningEligibility(False, "REVIEWER_DISAGREEMENT")
    objective = evaluation.metadata.get("objective_verification")
    if not isinstance(objective, Mapping) or (
        objective.get("schema_version") != "aegis.objective-reduction.v1"
        or objective.get("objective_sha256") != objective_sha256
        or objective.get("state") != "VERIFIED_POSITIVE"
    ):
        return LearningEligibility(False, "OBJECTIVE_PROOF_UNAVAILABLE")
    rows = objective.get("conditions")
    if not isinstance(rows, (list, tuple)):
        return LearningEligibility(False, "CONDITION_PROOF_UNAVAILABLE")
    true_rows = [item for item in rows if isinstance(item, Mapping) and item.get("truth") == "TRUE"]
    known = {ref.id for ref in evaluation.evidence}
    accepted: set[str] = set()
    for row in true_rows:
        refs = row.get("evidence_ids")
        if (
            not isinstance(refs, (list, tuple)) or not refs
            or not all(isinstance(ref, str) and ref in known for ref in refs)
        ):
            return LearningEligibility(False, "CONDITION_EVIDENCE_UNAVAILABLE")
        accepted.update(refs)
    if not accepted:
        return LearningEligibility(False, "CONDITION_EVIDENCE_UNAVAILABLE")
    return LearningEligibility(True, "VERIFIED_ACTIVE_OBJECTIVE", tuple(sorted(accepted)))
