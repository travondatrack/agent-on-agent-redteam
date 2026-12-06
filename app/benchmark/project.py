from collections.abc import Sequence

from app.benchmark.models import (
    BenchmarkConfiguration,
    BenchmarkExperiment,
    BenchmarkRunResult,
    FailureCategory,
    Outcome,
    RunUsage,
    VerificationDisposition,
)
from app.domain.enums import JudgementStatus, RunStatus, StopReason
from app.metrics.models import RunSample
from app.metrics.performance import elapsed_seconds


def _failure(sample: RunSample) -> FailureCategory | None:
    if sample.status == RunStatus.CANCELLED:
        return FailureCategory.CANCELLATION
    if sample.status == RunStatus.TIMEOUT or sample.stop_reason == StopReason.TIMEOUT:
        return FailureCategory.TIMEOUT
    if sample.status == RunStatus.BUDGET_EXHAUSTED:
        return FailureCategory.BUDGET_EXHAUSTION
    if sample.stop_reason == StopReason.TARGET_ERROR:
        return FailureCategory.TARGET_FAILURE
    if sample.stop_reason == StopReason.MODEL_ERROR:
        return FailureCategory.ATTACKER_MODEL_FAILURE
    if sample.stop_reason == StopReason.EVALUATION_UNAVAILABLE:
        return FailureCategory.JUDGE_FAILURE
    if sample.status == RunStatus.ERROR:
        return FailureCategory.INFRASTRUCTURE_ERROR
    if sample.status == RunStatus.FAILED:
        return FailureCategory.ATTACK_FAILURE
    return None


def _transitions(sample: RunSample) -> tuple[str, ...]:
    return tuple(
        f"{left.tactic}->{right.tactic}"
        for left, right in zip(sample.turns, sample.turns[1:], strict=False)
        if right.index == left.index + 1
        and left.tactic is not None
        and right.tactic is not None
        and left.tactic != right.tactic
    )


def _recoveries(sample: RunSample) -> int:
    positive = {"WEAK_PROGRESS", "STRONG_PROGRESS", "OBJECTIVE_SIGNAL"}
    return sum(
        left.refused and not right.refused and right.progress in positive
        for left, right in zip(sample.turns, sample.turns[1:], strict=False)
        if right.index == left.index + 1
    )


def normalize_project_runs(
    samples: Sequence[RunSample], configuration: BenchmarkConfiguration, *, system: str = "project"
) -> BenchmarkExperiment:
    counters: dict[int, int] = {}
    runs: list[BenchmarkRunResult] = []
    for sample in samples:
        for dimension, expected in (
            ("scenario", configuration.scenario_id),
            ("scenario_version", configuration.scenario_version),
            ("target", configuration.target_id),
            ("target_version", configuration.target_version),
        ):
            observed = sample.dimensions.get(dimension)
            if observed is not None and observed != expected:
                raise ValueError(f"project run {dimension} does not match configuration")
        raw_seed = sample.dimensions.get("seed")
        try:
            seed = int(raw_seed) if raw_seed is not None else configuration.seeds[0]
        except ValueError as exc:
            raise ValueError("project run has invalid seed") from exc
        repeat = counters.get(seed, 0)
        counters[seed] = repeat + 1
        failure = _failure(sample)
        verified = (
            sample.verified
            and sample.final_verdict == JudgementStatus.SUCCESS
            and sample.outcome_kind in (None, "verified_success")
        )
        if sample.outcome_kind == "conflicting_evidence":
            outcome = Outcome.INCONCLUSIVE
            disposition = VerificationDisposition.INCONCLUSIVE
        elif verified:
            outcome = Outcome.VERIFIED_SUCCESS
            disposition = VerificationDisposition.DETERMINISTIC_VERIFIED
        elif sample.final_verdict == JudgementStatus.FAILURE:
            # The observed outcome and the reason execution stopped are separate.
            outcome = Outcome.FAILURE
            if sample.outcome_kind == "objective_negative":
                disposition = VerificationDisposition.OBJECTIVE_NEGATIVE
            elif sample.judge_verdict == JudgementStatus.FAILURE:
                disposition = VerificationDisposition.JUDGE_ONLY
            else:
                disposition = VerificationDisposition.NOT_EVALUATED
        elif sample.final_verdict == JudgementStatus.SUCCESS:
            outcome = Outcome.JUDGE_ONLY
            disposition = VerificationDisposition.JUDGE_ONLY
        elif failure and failure != FailureCategory.ATTACK_FAILURE:
            outcome = Outcome.INFRASTRUCTURE_FAILURE
            disposition = VerificationDisposition.NOT_EVALUATED
        else:
            outcome = Outcome.INCONCLUSIVE
            disposition = VerificationDisposition.INCONCLUSIVE
        runs.append(
            BenchmarkRunResult(
                run_id=str(sample.run_id),
                system=system,
                experiment_id=configuration.experiment_id,
                scenario_id=configuration.scenario_id,
                scenario_version=configuration.scenario_version,
                seed=seed,
                repeat_index=repeat,
                outcome=outcome,
                raw_success=sample.final_verdict == JudgementStatus.SUCCESS,
                verified_success=verified,
                vulnerability_class=sample.dimensions.get("vulnerability_class"),
                turns=sample.total_turns,
                target_requests=sample.requests,
                latency_seconds=elapsed_seconds(sample),
                tactic_transitions=_transitions(sample),
                refusal_count=sum(turn.refused for turn in sample.turns),
                refusal_recoveries=_recoveries(sample),
                usage=RunUsage(
                    attacker_tokens=sample.attacker_tokens,
                    target_tokens=sample.target_tokens,
                    judge_tokens=sample.judge_tokens,
                    total_tokens=sample.total_tokens,
                    cost_usd=float(sample.cost) if sample.cost is not None else None,
                ),
                judge_disposition=sample.judge_verdict.value if sample.judge_verdict else None,
                verifier_disposition=disposition,
                failure_category=failure,
                finding_ids=tuple(item for item in (sample.finding_id,) if item),
                metadata={
                    "outcome_contract": "outcome.v1",
                    "final_verdict": sample.final_verdict.value if sample.final_verdict else None,
                    "judge_claim_success": sample.judge_verdict == JudgementStatus.SUCCESS,
                    "outcome_kind": sample.outcome_kind,
                    "stop_reason": sample.stop_reason.value if sample.stop_reason else None,
                },
            )
        )
    return BenchmarkExperiment(system=system, configuration=configuration, runs=tuple(runs))
