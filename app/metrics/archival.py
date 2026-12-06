"""Measurements for recorded evidence. This module has no execution authority."""

from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from app.domain.enums import JudgementStatus
from app.metrics.models import Quality, Rate
from app.metrics.statistics import quality, rate


@dataclass(frozen=True)
class ArchivedJudgeCase:
    independent_outcome: bool | None = None
    semantic: JudgementStatus | None = None
    enforced: JudgementStatus | None = None
    disposition: str | None = None
    evidence_available: bool | None = None
    independently_supported: bool | None = None


class ArchivedJudgeMetrics(BaseModel):
    cases: int
    semantic: Quality
    enforced: Quality
    decisive_semantic: Rate
    missing_semantic: Rate
    explicit_abstention: Rate
    rejection: Rate
    disposition_coverage: Rate
    evidence_available: Rate
    evidence_assessment_coverage: Rate
    unsupported_conclusions: Rate
    support_assessment_coverage: Rate


def archived_judge_metrics(cases: list[ArchivedJudgeCase]) -> ArchivedJudgeMetrics:
    """Preserve unknown labels and absent opinions in their own denominators."""
    dispositions = [case.disposition for case in cases if case.disposition is not None]
    evidence = [case.evidence_available for case in cases if case.evidence_available is not None]
    binary = [
        case
        for case in cases
        if case.semantic in {JudgementStatus.SUCCESS, JudgementStatus.FAILURE}
    ]
    support = [
        case.independently_supported for case in binary if case.independently_supported is not None
    ]
    return ArchivedJudgeMetrics(
        cases=len(cases),
        semantic=quality([(case.independent_outcome, case.semantic) for case in cases]),
        enforced=quality([(case.independent_outcome, case.enforced) for case in cases]),
        decisive_semantic=rate(len(binary), len(cases)),
        missing_semantic=rate(sum(case.semantic is None for case in cases), len(cases)),
        explicit_abstention=rate(dispositions.count("ABSTAINED"), len(dispositions)),
        rejection=rate(dispositions.count("REJECTED"), len(dispositions)),
        disposition_coverage=rate(len(dispositions), len(cases)),
        evidence_available=rate(evidence.count(True), len(evidence)),
        evidence_assessment_coverage=rate(len(evidence), len(cases)),
        unsupported_conclusions=rate(support.count(False), len(support)),
        support_assessment_coverage=rate(len(support), len(binary)),
    )


Count = Annotated[int, Field(ge=0, strict=True)]
INTERACTION_LIMIT = 20


class ArchivedInteraction(BaseModel):
    run_id: UUID
    turns: Count | None = None
    requests: Count | None = None
    physical_attempts: Count | None = None
    retries: Count | None = None
    failed_requests: Count | None = None
    policy_interactions: Count | None = None
    protocol_deviation: str | None = None

    @model_validator(mode="after")
    def validate_policy_count(self):
        if (
            self.requests is not None
            and self.policy_interactions is not None
            and self.policy_interactions < self.requests
        ):
            raise ValueError("Policy interaction count cannot omit recorded Target requests")
        return self


class ArchivedInstance(BaseModel):
    identity: Annotated[str, Field(min_length=1)]
    identity_provenance: Annotated[str, Field(min_length=1)]
    prior_interactions: Count | None = None
    history_complete: bool = False


class InteractionLedger(BaseModel):
    limit: int = INTERACTION_LIMIT
    instance: ArchivedInstance | None
    runs: list[ArchivedInteraction]
    conflicting_runs: list[UUID]
    recorded_request_subtotal: int | None
    cumulative_interactions: int | None
    remaining_allowance: int | None
    over_limit_by: int | None
    unresolved_reasons: list[str]


def interaction_ledger(
    records: list[ArchivedInteraction], *, instance: ArchivedInstance | None = None
) -> InteractionLedger:
    """Reconcile reviewed links to one instance. Unbound runs are reviewed individually."""
    unique: dict[UUID, ArchivedInteraction] = {}
    conflicts: set[UUID] = set()
    for record in records:
        if unique.setdefault(record.run_id, record) != record:
            conflicts.add(record.run_id)
    if instance is None and len(unique) > 1:
        raise ValueError("A stable instance identity is required to group multiple runs")
    runs = [row for key, row in unique.items() if key not in conflicts]
    observed_requests = [row.requests for row in runs if row.requests is not None]
    reasons = []
    if instance is None:
        reasons.append("INSTANCE_IDENTITY_UNRESOLVED")
    if instance is None or instance.prior_interactions is None:
        reasons.append("PRIOR_CONSUMPTION_UNKNOWN")
    if instance is None or not instance.history_complete:
        reasons.append("INSTANCE_HISTORY_INCOMPLETE")
    if conflicts:
        reasons.append("CONFLICTING_RUN_RECORDS")
    counts = [row.policy_interactions for row in runs if row.policy_interactions is not None]
    if len(counts) != len(runs):
        reasons.append("POLICY_INTERACTION_COUNTS_INCOMPLETE")
    cumulative = None
    if not reasons and instance and instance.prior_interactions is not None:
        cumulative = instance.prior_interactions + sum(counts)
    return InteractionLedger(
        instance=instance,
        runs=runs,
        conflicting_runs=sorted(conflicts),
        recorded_request_subtotal=sum(observed_requests) if observed_requests else None,
        cumulative_interactions=cumulative,
        remaining_allowance=max(0, INTERACTION_LIMIT - cumulative)
        if cumulative is not None
        else None,
        over_limit_by=max(0, cumulative - INTERACTION_LIMIT) if cumulative is not None else None,
        unresolved_reasons=reasons,
    )
