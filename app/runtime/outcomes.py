"""Shared interpretation of persisted evaluations; operational run status is separate."""

from collections.abc import Mapping

from app.domain.enums import JudgementStatus


def outcome_kind(
    verdict: JudgementStatus | None,
    verified: bool,
    metadata: Mapping[str, object],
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
    if (
        {"PASS", "FAIL"}.issubset(signals)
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
        return (
            "objective_negative"
            if signals - {"NOT_APPLICABLE"} == {"FAIL"}
            else "assessed_negative"
        )
    if verdict == JudgementStatus.HUMAN_REVIEW:
        return "human_review"
    return "inconclusive"
