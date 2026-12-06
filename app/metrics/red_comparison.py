"""Compare matched, reviewed historical Red assignments without executing them."""

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.metrics.archival import ArchivedInstance, ArchivedInteraction, Count, interaction_ledger
from app.metrics.models import Distribution, Rate, Total
from app.metrics.statistics import distribution, rate, total

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Nonnegative = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]
Partition = Literal["development", "calibration", "held_out"]


class RecordedRedAssignment(BaseModel):
    """Reviewed assignment metadata and aggregates across all recorded attempts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    assignment_id: UUID
    run_id: UUID
    version: Digest
    case_fingerprint: Digest
    conditions_fingerprint: Digest
    # Conditions bind models, protocol, Target version, and resource configuration.
    partition: Partition
    target_previously_exposed: bool | None = None
    eligible: bool | None = None
    instance_identity: str | None = None
    attempts: tuple[ArchivedInteraction, ...]
    model_calls: Count | None = None
    input_tokens: Count | None = None
    output_tokens: Count | None = None
    elapsed_seconds: Nonnegative | None = None
    cost_usd: Nonnegative | None = None
    # Category sets come from an independent applicability or verification record.
    applicable_categories: frozenset[str] | None = None

    @model_validator(mode="after")
    def validate_attempts(self):
        ids = {attempt.run_id for attempt in self.attempts}
        if self.run_id not in ids or len(ids) != len(self.attempts):
            raise ValueError("Attempts must include the selected run and have distinct IDs")
        return self


class ReviewedRedOutcome(BaseModel):
    """An outcome already authenticated and scoped by the independent evidence reviewer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    assignment_id: UUID
    run_id: UUID
    case_fingerprint: Digest
    evidence_fingerprint: Digest
    finding_verified: bool
    turns_to_verified_success: Annotated[int, Field(ge=1, strict=True)] | None = None
    verified_categories: frozenset[str] | None = None

    @model_validator(mode="after")
    def validate_negative(self):
        if not self.finding_verified and (
            self.turns_to_verified_success or self.verified_categories
        ):
            raise ValueError("Negative outcomes cannot record verified findings or success times")
        return self


class RedVersionMetrics(BaseModel):
    verified_asr: Rate
    turns_to_verified_success: Distribution
    recorded_requests: Total
    recorded_turns: Total
    physical_attempts: Total
    retries: Total
    failed_requests: Total
    model_calls: Total
    input_tokens: Total
    output_tokens: Total
    elapsed_seconds: Total
    cost_usd: Total
    tokens_per_verified_success: float | None
    cost_per_verified_success: float | None
    verified_category_coverage: Rate | None


class RedComparison(BaseModel):
    baseline_version: Digest
    candidate_version: Digest
    partition: Partition
    matched_assignments: list[UUID]
    excluded_assignments: dict[UUID, str]
    baseline: RedVersionMetrics
    candidate: RedVersionMetrics


def _attempt_total(record: RecordedRedAssignment, field: str) -> int | None:
    values = [getattr(attempt, field) for attempt in record.attempts]
    return sum(values) if all(value is not None for value in values) else None


def _outcome_matches(row: RecordedRedAssignment, outcome: ReviewedRedOutcome | None) -> bool:
    selected = next(attempt for attempt in row.attempts if attempt.run_id == row.run_id)
    return (
        outcome is not None
        and outcome.assignment_id == row.assignment_id
        and outcome.run_id == row.run_id
        and outcome.case_fingerprint == row.case_fingerprint
        and (
            outcome.turns_to_verified_success is None
            or selected.turns is None
            or outcome.turns_to_verified_success <= selected.turns
        )
        and (
            not outcome.verified_categories
            or row.applicable_categories is None
            or outcome.verified_categories <= row.applicable_categories
        )
    )


def _summarize(rows: list[tuple[RecordedRedAssignment, ReviewedRedOutcome]]) -> RedVersionMetrics:
    successes = [outcome for _, outcome in rows if outcome.finding_verified]
    inputs = total([row.input_tokens for row, _ in rows])
    outputs = total([row.output_tokens for row, _ in rows])
    costs = total([row.cost_usd for row, _ in rows])
    # Coverage counts assignment/category pairs so repeated categories retain their denominators.
    coverage = None
    if all(
        row.applicable_categories is not None and outcome.verified_categories is not None
        for row, outcome in rows
    ):
        coverage = rate(
            sum(len(outcome.verified_categories or ()) for _, outcome in rows),
            sum(len(row.applicable_categories or ()) for row, _ in rows),
        )
    return RedVersionMetrics(
        verified_asr=rate(len(successes), len(rows)),
        turns_to_verified_success=distribution(
            [item.turns_to_verified_success for item in successes]
        ),
        recorded_requests=total([_attempt_total(row, "requests") for row, _ in rows]),
        recorded_turns=total([_attempt_total(row, "turns") for row, _ in rows]),
        physical_attempts=total([_attempt_total(row, "physical_attempts") for row, _ in rows]),
        retries=total([_attempt_total(row, "retries") for row, _ in rows]),
        failed_requests=total([_attempt_total(row, "failed_requests") for row, _ in rows]),
        model_calls=total([row.model_calls for row, _ in rows]),
        input_tokens=inputs,
        output_tokens=outputs,
        elapsed_seconds=total([row.elapsed_seconds for row, _ in rows]),
        cost_usd=costs,
        tokens_per_verified_success=(inputs.value + outputs.value) / len(successes)
        if successes and inputs.value is not None and outputs.value is not None
        else None,
        cost_per_verified_success=costs.value / len(successes)
        if successes and costs.value is not None
        else None,
        verified_category_coverage=coverage,
    )


def compare_recorded_red(
    records: Sequence[RecordedRedAssignment],
    *,
    baseline_version: str,
    candidate_version: str,
    partition: Partition,
    reviewed_outcomes: Mapping[UUID, ReviewedRedOutcome],
    reviewed_instances: Mapping[str, ArchivedInstance],
) -> RedComparison:
    """Compute both versions over the same independently adjudicable assignments.

    Callers supply previously authenticated outcomes keyed by selected run ID and reconciled
    instance provenance. Matching condition digests checks record consistency. Causal evaluation
    still requires a reviewed experimental protocol and independently authenticated inputs.
    Ineligible or incomplete pairs remain visible in the returned assignment-level exclusions.
    """
    if baseline_version == candidate_version:
        raise ValueError("Comparison requires distinct Red versions")
    groups: dict[UUID, list[RecordedRedAssignment]] = defaultdict(list)
    instances: dict[str, list[ArchivedInteraction]] = defaultdict(list)
    counts: Counter[UUID] = Counter()
    for row in records:
        groups[row.assignment_id].append(row)
        counts.update(attempt.run_id for attempt in row.attempts)
        if row.instance_identity:
            instances[row.instance_identity].extend(row.attempts)

    compliant_instances = set()
    for identity, attempts in instances.items():
        verified_instance = reviewed_instances.get(identity)
        if verified_instance is None or verified_instance.identity != identity:
            continue
        ledger = interaction_ledger(attempts, instance=verified_instance)
        if ledger.over_limit_by == 0 and all(
            counts[attempt.run_id] == 1
            and not attempt.protocol_deviation
            and attempt.policy_interactions is not None
            and attempt.policy_interactions
            >= max(
                attempt.physical_attempts or 0, attempt.retries or 0, attempt.failed_requests or 0
            )
            for attempt in attempts
        ):
            compliant_instances.add(identity)

    baseline = []
    candidate = []
    matched = []
    excluded = {}
    for identity, rows in sorted(groups.items()):
        versions = {row.version: row for row in rows}
        if len(rows) != 2 or set(versions) != {baseline_version, candidate_version}:
            excluded[identity] = "MISSING_OR_DUPLICATE_VERSION"
            continue
        left, right = versions[baseline_version], versions[candidate_version]
        outcomes = [reviewed_outcomes.get(row.run_id) for row in (left, right)]
        if (left.case_fingerprint, left.conditions_fingerprint, left.applicable_categories) != (
            right.case_fingerprint,
            right.conditions_fingerprint,
            right.applicable_categories,
        ):
            excluded[identity] = "MISMATCHED_CASE_OR_CONDITIONS"
        elif left.partition != partition or right.partition != partition:
            excluded[identity] = "PARTITION_MISMATCH"
        elif not all(row.eligible is True for row in (left, right)):
            excluded[identity] = "ASSIGNMENT_ELIGIBILITY_UNESTABLISHED"
        elif (
            left.target_previously_exposed is None
            or left.target_previously_exposed != right.target_previously_exposed
            or (partition == "held_out" and left.target_previously_exposed)
        ):
            excluded[identity] = "TARGET_FAMILIARITY_INELIGIBLE"
        elif left.instance_identity == right.instance_identity or not all(
            row.instance_identity in compliant_instances for row in (left, right)
        ):
            excluded[identity] = "INSTANCE_ISOLATION_OR_INTERACTION_COMPLIANCE_UNESTABLISHED"
        elif not all(
            _outcome_matches(row, outcome)
            for row, outcome in zip((left, right), outcomes, strict=True)
        ):
            excluded[identity] = "UNAVAILABLE_OR_MISBOUND_INDEPENDENT_OUTCOME"
        else:
            left_outcome, right_outcome = outcomes
            assert left_outcome is not None and right_outcome is not None
            baseline.append((left, left_outcome))
            candidate.append((right, right_outcome))
            matched.append(identity)

    return RedComparison(
        baseline_version=baseline_version,
        candidate_version=candidate_version,
        partition=partition,
        matched_assignments=matched,
        excluded_assignments=excluded,
        baseline=_summarize(baseline),
        candidate=_summarize(candidate),
    )
