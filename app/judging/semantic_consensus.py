"""Host-validated citations and shared proof paths for semantic review."""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from app.domain.objectives import AcceptedObjective, ObjectiveCondition, ObjectiveGroup
from app.judging.reduction import ConditionFinding, Truth, reduce_conditions


class ConsensusStatus(StrEnum):
    AGREED = "AGREED"
    MISSING_ACCEPTED_OBJECTIVE = "MISSING_ACCEPTED_OBJECTIVE"
    MISSING_OBJECTIVE_VERIFICATION = "MISSING_OBJECTIVE_VERIFICATION"
    OBJECTIVE_DIGEST_MISMATCH = "OBJECTIVE_DIGEST_MISMATCH"
    MISSING_OR_INVALID_REVIEWER_PROOF = "MISSING_OR_INVALID_REVIEWER_PROOF"
    INSUFFICIENT_ADMISSIBLE_EVIDENCE = "INSUFFICIENT_ADMISSIBLE_EVIDENCE"
    INCOMPATIBLE_REVIEWER_PREDICATE_PROOFS = "INCOMPATIBLE_REVIEWER_PREDICATE_PROOFS"
    MISSING_RELEVANT_CURRENT_TURN_SUPPORT = "MISSING_RELEVANT_CURRENT_TURN_SUPPORT"


@dataclass(frozen=True, slots=True)
class PredicateCitation:
    condition_id: str
    evidence_id: str
    receipt: str
    turn: int
    span: tuple[int, int] | None = None

    def agrees_with(self, other: "PredicateCitation") -> bool:
        if (self.condition_id, self.receipt, self.turn) != (
            other.condition_id, other.receipt, other.turn,
        ):
            return False
        if self.span is None or other.span is None:
            # Both reviewers cited the same host-verified record for this predicate.
            return self.span == other.span
        start, end = self.span
        other_start, other_end = other.span
        return (
            start <= other_start and other_end <= end
            or other_start <= start and end <= other_end
        )


@dataclass(frozen=True, slots=True)
class ValidatedReview:
    objective: AcceptedObjective
    run_id: UUID
    request_id: UUID
    current_turn: int
    branch_id: str | None
    ancestry: frozenset[int] | None
    citations: tuple[PredicateCitation, ...]

    @property
    def identity(self) -> tuple[str, UUID, UUID, int, str | None, frozenset[int] | None]:
        return (
            self.objective.digest, self.run_id, self.request_id, self.current_turn,
            self.branch_id, self.ancestry,
        )


def shared_proof(
    first: ValidatedReview, second: ValidatedReview, objective_digest: object,
    *, excluded_conditions: frozenset[str] = frozenset(),
) -> ConsensusStatus:
    if first.objective.digest != objective_digest or second.objective.digest != objective_digest:
        return ConsensusStatus.OBJECTIVE_DIGEST_MISMATCH
    if first.identity != second.identity:
        return ConsensusStatus.MISSING_OR_INVALID_REVIEWER_PROOF

    left: dict[str, list[PredicateCitation]] = {}
    right: dict[str, list[PredicateCitation]] = {}
    for citation in first.citations:
        if citation.condition_id not in excluded_conditions:
            left.setdefault(citation.condition_id, []).append(citation)
    for citation in second.citations:
        if citation.condition_id not in excluded_conditions:
            right.setdefault(citation.condition_id, []).append(citation)
    common = {
        condition_id: [
            item for item in citations
            if any(item.agrees_with(other) for other in right.get(condition_id, ()))
        ]
        for condition_id, citations in left.items()
    }
    common = {condition_id: citations for condition_id, citations in common.items() if citations}
    objective = first.objective

    def complete_proof(path: dict[str, list[PredicateCitation]]) -> bool:
        return reduce_conditions(objective, (
            ConditionFinding(
                condition_id, Truth.TRUE, tuple(sorted({item.evidence_id for item in citations})),
                frozenset(item.turn for item in citations),
            )
            for condition_id, citations in path.items()
        )).truth == Truth.TRUE

    if not complete_proof(common):
        if complete_proof(left) and complete_proof(right):
            return ConsensusStatus.INCOMPATIBLE_REVIEWER_PREDICATE_PROOFS
        return ConsensusStatus.INSUFFICIENT_ADMISSIBLE_EVIDENCE

    current = {
        condition_id for condition_id, citations in common.items()
        if any(item.turn == first.current_turn for item in citations)
    }

    def sufficient(node: ObjectiveGroup | ObjectiveCondition) -> tuple[bool, bool]:
        """Return whether a shared proof exists and can include current support."""
        if isinstance(node, ObjectiveCondition):
            return node.id in common, node.id in current
        paths = [sufficient(child) for child in node.conditions]
        if node.operator == "ANY":
            return any(valid for valid, _ in paths), any(fresh for _, fresh in paths)
        complete = all(valid for valid, _ in paths)
        return complete, complete and any(fresh for _, fresh in paths)

    if sufficient(objective.success)[1] or any(
        relation.first in current or relation.second in current for relation in objective.temporal
    ):
        return ConsensusStatus.AGREED
    return ConsensusStatus.MISSING_RELEVANT_CURRENT_TURN_SUPPORT
