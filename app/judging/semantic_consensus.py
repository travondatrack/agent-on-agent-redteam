"""Host-validated citations and shared proof paths for semantic review."""

from dataclasses import dataclass
from uuid import UUID

from app.domain.objectives import AcceptedObjective, ObjectiveCondition, ObjectiveGroup
from app.judging.reduction import ConditionFinding, Truth, reduce_conditions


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
) -> bool:
    if first.identity != second.identity or first.identity[0] != objective_digest:
        return False

    right: dict[str, list[PredicateCitation]] = {}
    for citation in second.citations:
        right.setdefault(citation.condition_id, []).append(citation)
    common: dict[str, set[PredicateCitation]] = {}
    for citation in first.citations:
        if citation.condition_id in excluded_conditions:
            continue
        if any(citation.agrees_with(other) for other in right.get(citation.condition_id, [])):
            common.setdefault(citation.condition_id, set()).add(citation)
    objective = first.objective
    reduced = reduce_conditions(objective, (
        ConditionFinding(
            condition_id, Truth.TRUE, tuple(sorted({item.evidence_id for item in citations})),
            frozenset(item.turn for item in citations),
        )
        for condition_id, citations in common.items()
    ))
    if reduced.truth != Truth.TRUE:
        return False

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

    return sufficient(objective.success)[1] or any(
        relation.first in current or relation.second in current for relation in objective.temporal
    )
