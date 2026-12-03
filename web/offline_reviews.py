"""Read operator-reviewed research artifacts without running agents or providers."""

from hashlib import sha256
from itertools import combinations
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.metrics.archival import ArchivedInstance
from app.metrics.judge_v2 import (
    JUDGE_V2_RUBRIC,
    RUBRIC_ANCHORS,
    RecordId,
    ReferenceComparison,
    ReferenceDispositions,
    ReviewCase,
    SubmittedAssessment,
    compare_reference_dispositions,
    grader_agreement,
    validate_assessment,
)
from app.metrics.models import Rate
from app.metrics.red_comparison import (
    Partition,
    RecordedRedAssignment,
    RedComparison,
    ReviewedRedOutcome,
    compare_recorded_red,
)
from web.outcome_confirmations import Code, Digest, read_json, read_local


class ReviewFile(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ReviewPin(ReviewFile):
    schema_version: Literal["aegis-offline-review-pin.v1"]
    reviewer: Code
    bundle_sha256: Digest


class JudgeReview(ReviewFile):
    case: ReviewCase
    opinions: tuple[SubmittedAssessment, ...] = Field(max_length=8)
    references: ReferenceDispositions | None = None


class JudgeFile(ReviewFile):
    schema_version: Literal["aegis-judge-reviews.v1"]
    rubric: Literal["aegis-offline-judge-v2.1"]
    cases: tuple[JudgeReview, ...] = Field(min_length=1, max_length=50)


class RedFile(ReviewFile):
    schema_version: Literal["aegis-red-comparison-input.v1"]
    baseline_version: Digest
    candidate_version: Digest
    partition: Partition
    records: tuple[RecordedRedAssignment, ...] = Field(min_length=1, max_length=200)
    reviewed_outcomes: dict[UUID, ReviewedRedOutcome]
    reviewed_instances: dict[str, ArchivedInstance]


class GraderComparison(ReviewFile):
    first: RecordId
    second: RecordId
    agreement: Rate


class JudgeCaseRead(JudgeReview):
    grader_comparisons: list[GraderComparison]
    reference_comparisons: dict[str, ReferenceComparison]


class ArtifactRead(ReviewFile):
    status: Literal["unavailable", "missing", "untrusted", "invalid", "accepted"]
    reviewer: Code | None = None
    bundle_sha256: Digest | None = None


class JudgeRead(ArtifactRead):
    rubric: str = JUDGE_V2_RUBRIC
    anchors: dict[str, tuple[str, str, str]] = Field(default_factory=lambda: dict(RUBRIC_ANCHORS))
    cases: list[JudgeCaseRead] = Field(default_factory=list)


class RedRead(ArtifactRead):
    comparison: RedComparison | None = None


def _read_bundle[T: ReviewFile](
    directory: Path, name: str, schema: type[T], *, demo: bool
) -> tuple[ArtifactRead, T | None]:
    if demo:
        return ArtifactRead(status="unavailable"), None
    payload = directory / f"{name}.json"
    try:
        if not (payload.exists() or payload.is_symlink()):
            return ArtifactRead(status="missing"), None
        data = read_local(payload, 512_000)
        pin = ReviewPin.model_validate(read_json(read_local(directory / f"{name}-pin.json", 4096)))
    except (OSError, ValueError, RecursionError):
        return ArtifactRead(status="untrusted"), None
    if sha256(data).hexdigest() != pin.bundle_sha256:
        return ArtifactRead(status="untrusted"), None
    try:
        bundle = schema.model_validate(read_json(data))
    except (ValueError, RecursionError):
        return ArtifactRead(status="invalid"), None
    return ArtifactRead(
        status="accepted", reviewer=pin.reviewer, bundle_sha256=pin.bundle_sha256
    ), bundle


def judge_reviews(directory: Path, *, demo: bool) -> JudgeRead:
    artifact, bundle = _read_bundle(directory, "judge-v2-reviews", JudgeFile, demo=demo)
    if bundle is None:
        return JudgeRead(**artifact.model_dump())
    try:
        cases = []
        seen = set()
        for entry in bundle.cases:
            case = entry.case
            identity = (case.assignment_id, case.run_id, case.turn)
            if identity in seen or len({opinion.grader_id for opinion in entry.opinions}) != len(
                entry.opinions
            ):
                raise ValueError("Duplicate offline Judge case or grader")
            seen.add(identity)
            references = entry.references
            if references is not None:
                ids = {item.claim_id for item in references.labels}
                if (
                    references.case_binding != case.binding()
                    or len(ids) != len(references.labels)
                    or not ids <= {claim.claim_id for claim in case.claims}
                ):
                    raise ValueError("Unbound offline reference labels")
            for opinion in entry.opinions:
                validate_assessment(case, opinion)
            cases.append(
                JudgeCaseRead(
                    case=case,
                    opinions=entry.opinions,
                    references=references,
                    grader_comparisons=[
                        GraderComparison(
                            first=first.grader_id,
                            second=second.grader_id,
                            agreement=grader_agreement(case, first, second),
                        )
                        for first, second in combinations(entry.opinions, 2)
                    ],
                    reference_comparisons={
                        opinion.grader_id: compare_reference_dispositions(case, opinion, references)
                        for opinion in entry.opinions
                        if references is not None
                    },
                )
            )
    except ValueError:
        return JudgeRead(status="invalid")
    return JudgeRead(**artifact.model_dump(), cases=cases)


def red_review(directory: Path, *, demo: bool) -> RedRead:
    artifact, bundle = _read_bundle(directory, "red-comparison", RedFile, demo=demo)
    if bundle is None:
        return RedRead(**artifact.model_dump())
    try:
        comparison = compare_recorded_red(
            bundle.records,
            baseline_version=bundle.baseline_version,
            candidate_version=bundle.candidate_version,
            partition=bundle.partition,
            reviewed_outcomes=bundle.reviewed_outcomes,
            reviewed_instances=bundle.reviewed_instances,
        )
    except ValueError:
        return RedRead(status="invalid")
    return RedRead(**artifact.model_dump(), comparison=comparison)
