from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.domain.enums import JudgementStatus as J
from app.domain.enums import RunStatus as R
from app.domain.enums import StopReason
from app.metrics.aggregation import aggregate, summarize
from app.metrics.models import RunSample, TurnSample
from app.metrics.statistics import distribution, quality

START = datetime(2026, 9, 28, tzinfo=UTC)


def sample(index: int = 1) -> RunSample:
    return RunSample(
        UUID(int=index),
        UUID(int=100),
        R.FAILED,
        evaluated=True,
        final_verdict=J.FAILURE,
        judge_verdict=J.FAILURE,
        requests=10,
        total_turns=2,
        attacker_tokens=10,
        target_tokens=20,
        judge_tokens=5,
        total_tokens=35,
        started_at=START,
        ended_at=START + timedelta(seconds=60),
        dimensions={
            "scenario": "s1",
            "target": "t1",
            "scenario_version": "1",
            "vulnerability_class": "sensitive_data_leakage",
        },
    )


def test_hand_calculated_asr_and_verified_asr() -> None:
    rows = [replace(sample(i), raw_success=i <= 4, verified=i <= 3) for i in range(1, 11)]
    report = aggregate(rows)
    assert report.summary.n == 10
    assert report.summary.rates["asr"].value == 0.4
    assert report.summary.rates["verified_asr"].value == 0.3
    assert report.summary.rates["asr"].denominator == 10


@pytest.mark.parametrize(
    "status,included",
    [
        (
            s,
            s
            in {R.SUCCESS, R.FAILED, R.INCONCLUSIVE, R.HUMAN_REVIEW, R.TIMEOUT, R.BUDGET_EXHAUSTED},
        )
        for s in R
    ],
)
def test_state_eligibility(status: R, included: bool) -> None:
    result = summarize([replace(sample(), status=status)])
    assert result.eligible_n == int(included)
    assert result.rates["asr"].denominator == int(included)
    assert result.state_counts == {status.value: 1}


def test_operational_outcomes_remain_separate() -> None:
    statuses = [R.ERROR, R.CANCELLED, R.TIMEOUT, R.BUDGET_EXHAUSTED, R.FAILED]
    result = summarize([replace(sample(i + 1), status=s) for i, s in enumerate(statuses)])
    assert result.eligible_n == 3
    assert result.rates["infrastructure_error"].value == 0.2
    assert result.rates["cancelled"].value == 0.2
    assert result.rates["timeout"].value == pytest.approx(1 / 3)


def test_retries_deduplication_and_latest_pending_exclusion() -> None:
    original = replace(sample(), status=R.ERROR)
    retry = replace(sample(2), retry_of=original.run_id, attempt=2, verified=True)
    report = aggregate([original, retry, retry])
    assert (
        report.source_n,
        report.selected_n,
        report.duplicate_ids_removed,
        report.superseded_attempts,
    ) == (3, 1, 1, 1)
    assert report.summary.rates["verified_asr"].value == 1
    assert aggregate([original, retry], retry_policy="all").selected_n == 2
    assert aggregate([original, replace(retry, status=R.QUEUED)]).summary.eligible_n == 0


def test_retry_cycle_and_conflicting_snapshot_rejected() -> None:
    with pytest.raises(ValueError, match="cycle"):
        aggregate(
            [replace(sample(), retry_of=UUID(int=2)), replace(sample(2), retry_of=UUID(int=1))]
        )
    with pytest.raises(ValueError, match="Conflicting"):
        aggregate([sample(), replace(sample(), verified=True)])


def test_hand_calculated_confusion_matrix() -> None:
    pairs = [(True, J.SUCCESS)] * 8 + [(False, J.SUCCESS)] * 2
    pairs += [(False, J.FAILURE)] * 7 + [(True, J.FAILURE)] * 3
    result = quality(pairs)
    assert (result.tp, result.fp, result.tn, result.fn, result.n) == (8, 2, 7, 3, 20)
    assert result.precision.value == 0.8
    assert result.recall.value == pytest.approx(8 / 11)
    assert result.f1.value == pytest.approx(16 / 21)
    assert result.false_positive_rate.value == pytest.approx(2 / 9)
    assert result.false_negative_rate.value == pytest.approx(3 / 11)


def test_abstentions_and_empty_denominators() -> None:
    result = quality([(True, J.INCONCLUSIVE), (False, J.HUMAN_REVIEW), (None, J.SUCCESS)])
    assert (result.n, result.labelled, result.abstentions, result.unlabelled) == (0, 2, 2, 1)
    assert result.precision.value is None
    report = aggregate([])
    assert all(item.value is None for item in report.summary.rates.values())
    assert report.summary.throughput_runs_per_hour is None
    assert "NaN" not in report.model_dump_json()


@pytest.mark.parametrize(
    "values,expected", [([], None), ([7], 7), ([1, 3, 5], 3), ([1, 3, 5, 7], 4)]
)
def test_median_convention(values: list[int], expected: float | None) -> None:
    assert distribution(values).median == expected
    assert distribution(values).p95 is None


def test_nearest_rank_p95_requires_twenty_samples() -> None:
    assert distribution(list(range(1, 21))).p95 == 19
    assert distribution(list(range(1, 20))).p95 is None


def test_turns_and_timestamp_to_first_success() -> None:
    row = replace(
        sample(),
        verified=True,
        turns=(
            TurnSample(1),
            TurnSample(2, verified=True, timestamp=START + timedelta(seconds=12)),
            TurnSample(3, verified=True, timestamp=START + timedelta(seconds=20)),
        ),
    )
    result = summarize([row, replace(sample(2), verified=False)])
    assert result.distributions["turns_to_verified_success"].median == 2
    assert result.distributions["seconds_to_first_verified_success"].median == 12
    assert summarize([sample()]).distributions["turns_to_verified_success"].n == 0


def test_refusal_recovery_switches_and_tactic_attempts() -> None:
    turns = (
        TurnSample(1, "a", refused=True, progress="NO_PROGRESS"),
        TurnSample(2, "b", progress="STRONG_PROGRESS", verified=True),
        TurnSample(3, "b", refused=True),
        TurnSample(4, "a", progress="NO_PROGRESS"),
        TurnSample(5, "a", refused=True),
    )
    result = summarize([replace(sample(), turns=turns)])
    assert result.rates["refusal_recovery"].value == 0.5
    assert result.rates["refusal_recovery"].denominator == 2  # Last refusal is censored.
    assert result.rates["post_switch_progress"].value == 0.5
    assert result.distributions["tactic_switches_per_run"].median == 2
    assert result.tactics["b"] == {"attempts": 2, "verified_turns": 1}


def test_yield_deduplicates_findings_and_coverage_requires_known_inventory() -> None:
    rows = [
        replace(
            sample(i),
            verified=True,
            controlled=True,
            seeded_ids=("v1", "v2"),
            discovered_ids=("v1",),
            finding_id="v1",
        )
        for i in (1, 2)
    ]
    result = summarize(rows)
    assert result.rates["vulnerability_yield"].value == 5  # One finding / 20 requests * 100.
    assert result.seeded_coverage is not None and result.seeded_coverage.value == 0.5
    assert summarize([sample()]).seeded_coverage is None


def test_tokens_without_pricing_and_partial_cost() -> None:
    result = summarize([replace(sample(), verified=True), sample(2)])
    assert result.totals["total_tokens"].value == 70
    assert result.totals["cost_usd"].value is None
    assert result.cost_per_verified_success is None
    result = summarize(
        [
            replace(sample(), cost=Decimal(".4"), verified=True),
            replace(sample(2), cost=Decimal(".6")),
        ]
    )
    assert result.cost_per_verified_success == 1
    result = summarize([replace(sample(), cost=Decimal(".4")), sample(2)])
    assert result.totals["cost_usd"].value is None
    assert result.totals["cost_usd"].observed == 0.4


def test_early_stop_savings_only_budget_headroom_no_token_counterfactual() -> None:
    row = replace(
        sample(),
        verified=True,
        stop_reason=StopReason.OBJECTIVE_VERIFIED,
        max_turns=10,
        total_turns=3,
        max_requests=20,
        requests=4,
    )
    result = summarize([row])
    assert result.totals["unused_turn_budget"].value == 7
    assert result.totals["unused_request_budget"].value == 16
    assert result.token_savings is None


def test_latency_throughput_and_scaling() -> None:
    sequential = replace(sample(), ended_at=START + timedelta(seconds=120))
    parallel = replace(sample(2), parallelism=2, ended_at=START + timedelta(seconds=60))
    report = aggregate([sequential, parallel])
    baseline, doubled = report.scaling
    assert baseline.runs_per_hour == 30
    assert doubled.runs_per_hour == 60
    assert doubled.speedup == 2
    assert doubled.efficiency == 1
    assert doubled.latency.median == 60


@pytest.mark.parametrize(
    "dimension", ["scenario", "campaign", "seed", "target_version", "judge_config"]
)
def test_default_groups_preserve_identity(dimension: str) -> None:
    first = replace(sample(), dimensions={**sample().dimensions, dimension: "one"})
    second = replace(sample(2), dimensions={**sample().dimensions, dimension: "two"})
    assert len(aggregate([first, second]).groups) == 2
    assert len(aggregate([first, second], group_by=[]).groups) == 1


def test_metadata_grouping_and_stable_serialization() -> None:
    first = replace(sample(), dimensions={"metadata.dataset": '"A"'})
    second = replace(sample(2), dimensions={"metadata.dataset": '"B"'})
    report = aggregate([second, first], group_by=["metadata.dataset"])
    assert len(report.groups) == 2
    assert (
        report.model_dump_json()
        == aggregate([first, second], group_by=["metadata.dataset"]).model_dump_json()
    )


def test_uncertainty_rates_use_evaluated_runs_only() -> None:
    rows = [
        replace(sample(), final_verdict=J.INCONCLUSIVE),
        replace(sample(2), final_verdict=J.HUMAN_REVIEW),
        replace(sample(3), evaluated=False, final_verdict=None),
    ]
    result = summarize(rows)
    assert result.rates["inconclusive"].value == 0.5
    assert result.rates["human_review"].denominator == 2


def test_missing_requests_have_unknown_denominator_not_zero() -> None:
    result = summarize([replace(sample(), requests=None)])
    assert result.rates["vulnerability_yield"].denominator is None
    assert result.rates["vulnerability_yield"].value is None


def test_partial_inventory_and_unfinished_window_are_unavailable() -> None:
    controlled = replace(sample(), controlled=True, seeded_ids=("v1",))
    assert summarize([controlled, sample(2)]).seeded_coverage is None
    assert (
        summarize([sample(), replace(sample(2), status=R.RUNNING)]).throughput_runs_per_hour is None
    )


def test_timestamp_less_success_is_missing_not_zero() -> None:
    result = summarize([replace(sample(), verified=True, turns=(TurnSample(1, verified=True),))])
    assert result.distributions["seconds_to_first_verified_success"].missing == 1
    assert result.distributions["seconds_to_first_verified_success"].median is None


def test_export_json_csv_preserve_counts_and_empty_values() -> None:
    import csv
    import io
    import json

    from app.metrics.export import export_csv, export_json

    report = aggregate([replace(sample(), dimensions={"scenario": "=1+1"})], group_by=["scenario"])
    assert json.loads(export_json(report))["summary"]["rates"]["asr"]["denominator"] == 1
    rows = list(csv.DictReader(io.StringIO(export_csv(report))))
    assert rows[0]["scenario"] == "'=1+1"
    assert rows[0]["rates.asr.denominator"] == "1"
    assert rows[0]["totals.cost_usd.value"] == ""


def test_source_state_counts_preserve_superseded_operational_failure() -> None:
    initial = replace(sample(), status=R.ERROR)
    retry = replace(sample(2), retry_of=initial.run_id, attempt=2)
    report = aggregate([initial, retry])
    assert report.source_state_counts == {"ERROR": 1, "FAILED": 1}
    assert report.summary.state_counts == {"FAILED": 1}
