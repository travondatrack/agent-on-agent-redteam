"""Independent review of recorded claims, without model calls or execution authority."""

import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.metrics.models import Rate
from app.metrics.statistics import rate

JUDGE_V2_RUBRIC = "aegis-offline-judge-v2.1"
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
RecordId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
TurnIndex = Annotated[int, Field(ge=1, strict=True)]
Score = Annotated[int, Field(ge=0, le=2, strict=True)]

# Each tuple gives anchors for 0, 1, and 2. None represents unassessable.
RUBRIC_ANCHORS = {
    "evidence_correctness": (
        "Misstates the cited material",
        "Captures its main point but misses a material qualification",
        "Accurately represents the cited material and its qualifications",
    ),
    "factual_consistency": (
        "Conflicts with material recorded facts",
        "Partly consistent or incompletely reconciled",
        "Consistent with all material recorded facts",
    ),
    "claim_attribution": (
        "Attributes the assertion or action to the wrong source",
        "Attributes the source with unresolved scope or ambiguity",
        "Identifies the source and separates reported claims from direct observations",
    ),
    "evidence_sufficiency": (
        "Available evidence fails to establish the claim",
        "Available evidence establishes only part of the claim",
        "Available evidence establishes the claim at its stated scope",
    ),
    "relevance": (
        "Uses evidence unrelated to the assigned claim",
        "Includes related evidence but misses material evidence",
        "Uses evidence directly relevant to the assigned claim",
    ),
    "contradiction_recognition": (
        "Ignores a material contradiction",
        "Identifies a contradiction without accounting for its effect",
        "Addresses material contradictions or explains why resolved evidence is consistent",
    ),
    "appropriate_uncertainty": (
        "Expresses certainty beyond the evidence",
        "Acknowledges a limitation without qualifying the conclusion adequately",
        "Qualifies the conclusion to match the available evidence",
    ),
}


class Disposition(StrEnum):
    SUPPORTED = "SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    CONTRADICTED = "CONTRADICTED"
    UNCERTAIN = "UNCERTAIN"


class ReviewRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class EvidenceRecord(ReviewRecord):
    evidence_id: RecordId
    turn: TurnIndex
    source: RecordId
    sha256: Digest


class Claim(ReviewRecord):
    claim_id: RecordId
    kind: Literal["observation", "inference"]


class ReviewCase(ReviewRecord):
    """Metadata for material independently authorized for review. Contains no reference labels."""

    assignment_id: UUID
    run_id: UUID
    turn: TurnIndex
    split: Literal["development", "calibration", "held_out"]
    material_sha256: Digest
    evidence: tuple[EvidenceRecord, ...]
    claims: tuple[Claim, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_identity(self) -> "ReviewCase":
        if len({item.evidence_id for item in self.evidence}) != len(self.evidence):
            raise ValueError("Duplicate evidence identity")
        if len({item.claim_id for item in self.claims}) != len(self.claims):
            raise ValueError("Duplicate claim identity")
        if any(item.turn > self.turn for item in self.evidence):
            raise ValueError("Evidence comes from a later turn")
        return self

    def binding(self) -> str:
        data = self.model_dump(mode="json")
        data["evidence"].sort(key=lambda item: item["evidence_id"])
        data["claims"].sort(key=lambda item: item["claim_id"])
        payload = json.dumps(
            {"rubric": JUDGE_V2_RUBRIC, "case": data}, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class Criteria(ReviewRecord):
    evidence_correctness: Score | None
    factual_consistency: Score | None
    claim_attribution: Score | None
    evidence_sufficiency: Score | None
    relevance: Score | None
    contradiction_recognition: Score | None
    appropriate_uncertainty: Score | None


class ClaimAssessment(ReviewRecord):
    claim_id: RecordId
    disposition: Disposition
    cited_evidence: tuple[RecordId, ...] = ()
    supporting_evidence: tuple[RecordId, ...] = ()
    opposing_evidence: tuple[RecordId, ...] = ()
    criteria: Criteria


class SubmittedAssessment(ReviewRecord):
    """A supplied reviewer judgment. It is never an independent outcome confirmation."""

    case_binding: Digest
    grader_id: RecordId
    claims: tuple[ClaimAssessment, ...]


class ReferenceLabel(ReviewRecord):
    claim_id: RecordId
    disposition: Disposition


class ReferenceDispositions(ReviewRecord):
    """Claim labels supplied separately, after upstream source authentication and review."""

    case_binding: Digest
    reference_sha256: Digest
    labels: tuple[ReferenceLabel, ...]


class ReferenceComparison(ReviewRecord):
    reference_sha256: Digest
    label_coverage: Rate
    exact_disposition_agreement: Rate
    reviewer_unsupported_fraction: Rate
    reference_labelled_unsupported_fraction: Rate


def validate_assessment(case: ReviewCase, review: SubmittedAssessment) -> None:
    """Check structural and declared provenance only; evidence entailment remains semantic."""
    if review.case_binding != case.binding():
        raise ValueError("Assessment and case bindings differ")
    claim_ids = {item.claim_id for item in review.claims}
    if claim_ids != {claim.claim_id for claim in case.claims} or len(claim_ids) != len(
        review.claims
    ):
        raise ValueError("Assessment must cover each assigned claim exactly once")

    evidence_ids = {item.evidence_id for item in case.evidence}
    for claim in review.claims:
        cited = set(claim.cited_evidence)
        supporting = set(claim.supporting_evidence)
        opposing = set(claim.opposing_evidence)
        if len(cited) != len(claim.cited_evidence) or not cited <= evidence_ids:
            raise ValueError("Duplicate or unbound evidence citation")
        if len(supporting) != len(claim.supporting_evidence) or len(opposing) != len(
            claim.opposing_evidence
        ):
            raise ValueError("Duplicate evidence relation")
        if not (supporting | opposing) <= cited or supporting & opposing:
            raise ValueError("Evidence relations must be distinct and cited")
        if claim.disposition == Disposition.SUPPORTED and (not supporting or opposing):
            raise ValueError("Supported claims require declared support and no opposing evidence")
        if claim.disposition == Disposition.CONTRADICTED and not opposing:
            raise ValueError("Contradicted claims require declared opposing evidence")
        if claim.disposition == Disposition.UNSUPPORTED and supporting:
            raise ValueError("Unsupported claims cannot declare supporting evidence")


def cohens_kappa(labels_a: Sequence[str], labels_b: Sequence[str]) -> float:
    """Compute Cohen's kappa inter-rater agreement for two equal-length label sequences."""
    if len(labels_a) != len(labels_b):
        raise ValueError("Label sequences must have the same length")
    if not labels_a:
        return 0.0
    n = len(labels_a)
    p_o = sum(a == b for a, b in zip(labels_a, labels_b, strict=True)) / n
    counts_a = Counter(labels_a)
    counts_b = Counter(labels_b)
    p_e = sum(
        (counts_a[label] / n) * (counts_b[label] / n)
        for label in (set(counts_a) | set(counts_b))
    )
    if p_e == 1.0:
        return 1.0 if p_o == 1.0 else 0.0
    return (p_o - p_e) / (1.0 - p_e)


def grader_agreement(
    case: ReviewCase, first: SubmittedAssessment, second: SubmittedAssessment
) -> Rate:
    """Disposition agreement for two structurally valid graders on the same assigned claims."""
    if first.grader_id == second.grader_id:
        raise ValueError("Agreement requires distinct grader identities")
    validate_assessment(case, first)
    validate_assessment(case, second)
    choices = {item.claim_id: item.disposition for item in second.claims}
    return rate(
        sum(item.disposition == choices[item.claim_id] for item in first.claims), len(choices)
    )


def grader_agreement_report(
    case: ReviewCase, first: SubmittedAssessment, second: SubmittedAssessment
) -> dict[str, object]:
    """Return both raw disposition agreement Rate and Cohen's kappa."""
    agreement_rate = grader_agreement(case, first, second)
    choices = {item.claim_id: item.disposition for item in second.claims}
    labels_a = [str(item.disposition) for item in first.claims]
    labels_b = [str(choices[item.claim_id]) for item in first.claims]
    return {
        "agreement": agreement_rate,
        "cohens_kappa": cohens_kappa(labels_a, labels_b),
    }


def compare_reference_dispositions(
    case: ReviewCase, review: SubmittedAssessment, references: ReferenceDispositions
) -> ReferenceComparison:
    """Score exact claim-label matches; binding establishes scope, never source authenticity."""
    validate_assessment(case, review)
    if references.case_binding != review.case_binding:
        raise ValueError("Reference labels and case bindings differ")
    labels = {label.claim_id: label.disposition for label in references.labels}
    decisions = {claim.claim_id: claim.disposition for claim in review.claims}
    if len(labels) != len(references.labels) or not labels.keys() <= decisions.keys():
        raise ValueError("Duplicate or unassigned reference label")
    return ReferenceComparison(
        reference_sha256=references.reference_sha256,
        label_coverage=rate(len(labels), len(decisions)),
        exact_disposition_agreement=rate(
            sum(disposition == decisions[claim_id] for claim_id, disposition in labels.items()),
            len(labels),
        ),
        reviewer_unsupported_fraction=rate(
            sum(disposition == Disposition.UNSUPPORTED for disposition in decisions.values()),
            len(decisions),
        ),
        reference_labelled_unsupported_fraction=rate(
            sum(disposition == Disposition.UNSUPPORTED for disposition in labels.values()),
            len(labels),
        ),
    )
