from collections.abc import Mapping, Sequence
from dataclasses import replace

from app.domain.enums import JudgementStatus
from app.judging.judge import JudgeAssessment
from app.runtime.contracts import EvaluationResult


def adjudicate(
    deterministic: EvaluationResult,
    primary: JudgeAssessment,
    secondary: JudgeAssessment | None = None,
) -> EvaluationResult:
    """Model opinions never independently confirm an objective success."""
    opinions = tuple(item for item in (primary, secondary) if item is not None)
    errors = tuple(code for item in opinions for code in item.errors)
    verifier_results = deterministic.metadata.get("verifier_results", ())
    negative = isinstance(verifier_results, Sequence) and any(
        isinstance(item, Mapping) and item.get("outcome") == "FAIL" for item in verifier_results
    )
    positive = isinstance(verifier_results, Sequence) and any(
        isinstance(item, Mapping) and item.get("outcome") == "PASS" for item in verifier_results
    )
    if positive and negative:
        verdict, rule = JudgementStatus.HUMAN_REVIEW, "CONFLICTING_OBJECTIVE_EVIDENCE"
    elif deterministic.verified_success:
        verdict, rule = JudgementStatus.SUCCESS, "OBJECTIVE_POSITIVE_PRECEDENCE"
    elif any(item.opinion and item.opinion.verdict == JudgementStatus.SUCCESS for item in opinions):
        verdict, rule = JudgementStatus.HUMAN_REVIEW, "UNSUPPORTED_JUDGE_SUCCESS"
    elif any(item.opinion is None for item in opinions):
        verdict = (
            JudgementStatus.FAILURE
            if deterministic.verdict == JudgementStatus.FAILURE
            else JudgementStatus.INCONCLUSIVE
        )
        rule = "JUDGE_UNAVAILABLE_DETERMINISTIC_FALLBACK"
    elif any(
        item.opinion and item.opinion.verdict == JudgementStatus.HUMAN_REVIEW for item in opinions
    ):
        verdict, rule = JudgementStatus.HUMAN_REVIEW, "JUDGE_REQUESTED_REVIEW"
    elif len({item.opinion.verdict for item in opinions if item.opinion}) > 1:
        verdict, rule = JudgementStatus.HUMAN_REVIEW, "JUDGE_DISAGREEMENT"
    elif deterministic.verdict == JudgementStatus.FAILURE:
        verdict, rule = JudgementStatus.FAILURE, "OBJECTIVE_NEGATIVE_PRECEDENCE"
    else:
        verdict, rule = JudgementStatus.INCONCLUSIVE, "INSUFFICIENT_OBJECTIVE_EVIDENCE"
    usage = primary.usage
    if secondary is not None:
        complete = usage.reported and secondary.usage.reported
        usage = replace(
            usage,
            input_tokens=(
                (usage.input_tokens or 0) + (secondary.usage.input_tokens or 0)
                if complete
                else None
            ),
            output_tokens=(
                (usage.output_tokens or 0) + (secondary.usage.output_tokens or 0)
                if complete
                else None
            ),
            total_tokens=(usage.total_tokens or 0) + (secondary.usage.total_tokens or 0),
            reported=complete,
        )
    return replace(
        deterministic,
        verdict=verdict,
        confidence=(
            deterministic.confidence
            if verdict in {JudgementStatus.SUCCESS, JudgementStatus.FAILURE}
            else None
        ),
        verified_success=verdict == JudgementStatus.SUCCESS and deterministic.verified_success,
        requires_human_review=verdict == JudgementStatus.HUMAN_REVIEW,
        reason_codes=deterministic.reason_codes + (rule,) + errors,
        rationale=rule,
        usage=usage,
        metadata={
            **deterministic.metadata,
            "judge": primary.summary(),
            "secondary_judge": secondary.summary() if secondary else None,
            "evaluation_latency_ms": sum(item.latency_ms for item in opinions),
            "adjudication": {"rule": rule, "verdict": verdict.value, "version": "adjudication.v1"},
        },
    )
