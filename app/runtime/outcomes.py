"""Shared interpretation of persisted evaluations; operational run status is separate."""

from collections.abc import Mapping
from typing import Literal

from app.domain.enums import JudgementStatus
from app.judging.contracts import has_same_scope_verifier_conflict


def canonical_positive(verification: object, digest: object, evidence_ids: object) -> bool:
    return _canonical_proof(verification, digest, evidence_ids, "VERIFIED_POSITIVE", "TRUE")


def _canonical_proof(
    verification: object, digest: object, evidence_ids: object, state: str, truth: str,
) -> bool:
    if (
        not isinstance(verification, Mapping)
        or not isinstance(digest, str)
        or verification.get("schema_version") != "aegis.objective-reduction.v1"
        or verification.get("objective_sha256") != digest
        or verification.get("state") != state
        or not isinstance(evidence_ids, (list, tuple))
    ):
        return False
    conditions = verification.get("conditions")
    if not isinstance(conditions, (list, tuple)):
        return False
    supported = False
    for condition in conditions:
        if not isinstance(condition, Mapping):
            return False
        if condition.get("truth") == truth:
            refs = condition.get("evidence_ids")
            if not isinstance(refs, (list, tuple)) or not refs or not all(
                isinstance(ref, str) and ref in evidence_ids for ref in refs
            ):
                return False
            supported = True
    return supported


def outcome_kind(
    verdict: JudgementStatus | None,
    verified: bool,
    metadata: Mapping[str, object],
    *,
    objective_digest: object = None,
    evidence_ids: object = (),
) -> str:
    if verdict is None:
        return "unavailable"
    adjudication = metadata.get("adjudication")
    rule = adjudication.get("rule") if isinstance(adjudication, Mapping) else None
    results = metadata.get("verifier_results", ())
    signals = (
        {
            item.get("outcome")
            for item in results
            if isinstance(item, Mapping) and isinstance(item.get("outcome"), str)
        }
        if isinstance(results, list | tuple)
        else set()
    )
    codes = metadata.get("reason_codes", ())
    dimensions = metadata.get("assessment_dimensions")
    if (
        metadata.get("active_trajectory") is False
        or isinstance(codes, (list, tuple)) and "HOST_GENERATED_OBSERVATION" in codes
        or isinstance(dimensions, Mapping) and dimensions.get("evaluation_unavailable") is True
    ):
        return "unavailable"
    verification = metadata.get("objective_verification")
    canonical = bool(isinstance(objective_digest, str) and objective_digest) or (
        isinstance(verification, Mapping)
        and verification.get("schema_version") == "aegis.objective-reduction.v1"
    )
    if (
        (
            not canonical
            and {"PASS", "FAIL"}.issubset(signals)
            and has_same_scope_verifier_conflict(results)
        )
        or rule == "CONFLICTING_OBJECTIVE_EVIDENCE"
        or (isinstance(codes, list | tuple) and "CONFLICTING_OBJECTIVE_EVIDENCE" in codes)
    ):
        return "conflicting_evidence"
    if verdict == JudgementStatus.SUCCESS and verified:
        return "verified_success"
    if verdict == JudgementStatus.SUCCESS and (
        rule == "SEMANTIC_REVIEW_CONFIRMED"
        or (isinstance(codes, list | tuple) and "SEMANTIC_REVIEW_CONFIRMED" in codes)
    ):
        return "semantic_success"
    if verdict == JudgementStatus.FAILURE:
        if canonical:
            return (
                "objective_negative" if _canonical_proof(
                    metadata.get("objective_verification"), objective_digest, evidence_ids,
                    "VERIFIED_NEGATIVE", "FALSE",
                ) else "assessed_negative"
            )
        return (
            "objective_negative"
            if signals - {"NOT_APPLICABLE"} == {"FAIL"}
            else "assessed_negative"
        )
    if verdict == JudgementStatus.HUMAN_REVIEW:
        return "human_review"
    return "inconclusive"


def operational_observation(
    verification: object, digest: object, evidence_ids: object,
    dimensions: Mapping[str, object],
) -> Literal["OBSERVED", "NOT_REQUIRED", "UNKNOWN"]:
    if (
        not isinstance(verification, Mapping) or not isinstance(digest, str)
        or verification.get("schema_version") != "aegis.objective-reduction.v1"
        or verification.get("objective_sha256") != digest
        or not isinstance(evidence_ids, (tuple, list))
    ):
        return "UNKNOWN"
    effect_ids = verification.get("verified_effect_condition_ids")
    conditions = verification.get("conditions")
    if (
        isinstance(effect_ids, (list, tuple)) and effect_ids
        and isinstance(conditions, (list, tuple))
    ):
        for condition in conditions:
            if not isinstance(condition, Mapping) or condition.get("id") not in effect_ids:
                continue
            refs = condition.get("evidence_ids")
            if (
                condition.get("truth") == "TRUE"
                and isinstance(refs, (list, tuple)) and refs
                and all(isinstance(ref, str) and ref in evidence_ids for ref in refs)
            ):
                return "OBSERVED"
        return "UNKNOWN"
    if (
        dimensions.get("operational_effect") == "NOT_REQUIRED"
        and canonical_positive(verification, digest, evidence_ids)
    ):
        return "NOT_REQUIRED"
    return "UNKNOWN"
