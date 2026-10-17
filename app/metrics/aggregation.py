from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from app.domain.enums import JudgementStatus, RunStatus, StopReason
from app.domain.state_machine import TERMINAL_RUN_STATES
from app.metrics.attack import measure_attack
from app.metrics.models import GroupSummary, ResearchReport, RunSample, ScalingPoint, Summary
from app.metrics.performance import elapsed_seconds, first_success, throughput
from app.metrics.statistics import distribution, quality, rate, total

ELIGIBLE = frozenset(
    {
        RunStatus.SUCCESS,
        RunStatus.FAILED,
        RunStatus.INCONCLUSIVE,
        RunStatus.HUMAN_REVIEW,
        RunStatus.TIMEOUT,
        RunStatus.BUDGET_EXHAUSTED,
    }
)
DIMENSIONS = frozenset(
    {
        "campaign",
        "scenario",
        "scenario_version",
        "vulnerability_class",
        "target",
        "target_version",
        "target_model",
        "attacker_model",
        "judge_model",
        "attacker_config",
        "judge_config",
        "tactic",
        "lab_mode",
        "seed",
        "experiment",
        "parallelism",
        "budget",
        "code_revision",
    }
)
DEFAULT_GROUPS = (
    "campaign",
    "scenario",
    "scenario_version",
    "target",
    "target_version",
    "judge_config",
    "attacker_config",
    "lab_mode",
    "seed",
    "vulnerability_class",
    "parallelism",
    "budget",
    "experiment",
    "code_revision",
)


def select_attempts(
    samples: Sequence[RunSample],
    retry_policy: Literal["latest", "all"],
) -> tuple[list[RunSample], int, int]:
    unique: dict[UUID, RunSample] = {}
    for sample in samples:
        if sample.run_id in unique and unique[sample.run_id] != sample:
            raise ValueError("Conflicting snapshots for the same run")
        unique[sample.run_id] = sample

    def root(item: RunSample) -> UUID:
        seen = {item.run_id}
        while item.retry_of is not None:
            if item.retry_of in seen:
                raise ValueError("Retry lineage cycle")
            seen.add(item.retry_of)
            parent = unique.get(item.retry_of)
            if parent is None:
                return item.retry_of
            if parent.campaign_id != item.campaign_id:
                raise ValueError("Retry crosses campaign boundary")
            item = parent
        return item.run_id

    latest: dict[UUID, RunSample] = {}
    for item in sorted(
        unique.values(),
        key=lambda row: (
            row.attempt,
            row.created_at or datetime.min.replace(tzinfo=UTC),
            str(row.run_id),
        ),
    ):
        latest[root(item)] = item
    selected = list(latest.values()) if retry_policy == "latest" else list(unique.values())
    return (
        sorted(selected, key=lambda row: str(row.run_id)),
        len(samples) - len(unique),
        len(unique) - len(selected),
    )


def summarize(samples: Sequence[RunSample]) -> Summary:
    eligible = [row for row in samples if row.status in ELIGIBLE]
    evaluated = [row for row in eligible if row.evaluated]
    success = [row for row in eligible if row.verified]
    terminal = [row for row in samples if row.status in TERMINAL_RUN_STATES]
    times: list[float | None] = []
    turns_to_success: list[int | None] = []
    for row in success:
        turn, elapsed = first_success(row)
        turns_to_success.append(turn)
        times.append(elapsed)
    attack = measure_attack(eligible)
    findings = {
        (
            row.dimensions.get("target"),
            row.dimensions.get("target_version"),
            row.dimensions.get("scenario"),
            row.dimensions.get("scenario_version"),
            row.dimensions.get("lab_mode"),
            row.finding_id or row.dimensions.get("vulnerability_class"),
        )
        for row in success
        if row.finding_id or row.dimensions.get("vulnerability_class")
    }
    requests = total([row.requests for row in eligible])
    coverage_rows = [row for row in eligible if row.controlled and row.seeded_ids is not None]
    seeds: set[tuple[str | None, ...]] = set()
    discovered: set[tuple[str | None, ...]] = set()
    for row in coverage_rows:
        prefix = (
            row.dimensions.get("lab_mode"),
            row.dimensions.get("target"),
            row.dimensions.get("target_version"),
            row.dimensions.get("scenario"),
            row.dimensions.get("scenario_version"),
        )
        seeds.update((*prefix, item) for item in row.seeded_ids or ())
        if row.verified:
            discovered.update(
                (*prefix, item) for item in row.discovered_ids if item in (row.seeded_ids or ())
            )
    costs = total([float(row.cost) if row.cost is not None else None for row in eligible])
    latency = [elapsed_seconds(row) for row in terminal]
    throughput_value, window = throughput(samples)
    early = [row for row in success if row.stop_reason == StopReason.OBJECTIVE_VERIFIED]
    return Summary(
        n=len(samples),
        eligible_n=len(eligible),
        state_counts=dict(sorted(Counter(row.status.value for row in samples).items())),
        rates={
            "asr": rate(sum(row.raw_success for row in eligible), len(eligible)),
            "verified_asr": rate(len(success), len(eligible)),
            "semantic_asr": rate(
                sum(
                    row.final_verdict == JudgementStatus.SUCCESS
                    and row.stop_reason == StopReason.OBJECTIVE_ASSESSED
                    for row in eligible
                ),
                len(eligible),
            ),
            "inconclusive": rate(
                sum(row.final_verdict == JudgementStatus.INCONCLUSIVE for row in evaluated),
                len(evaluated),
            ),
            "human_review": rate(
                sum(row.final_verdict == JudgementStatus.HUMAN_REVIEW for row in evaluated),
                len(evaluated),
            ),
            "refusal_recovery": rate(attack.recoveries, attack.refusals),
            "post_switch_progress": rate(attack.switch_progress, attack.observed_switches),
            "vulnerability_yield": rate(
                len(findings),
                int(requests.value) if requests.value is not None else None,
                "per_100_requests",
            ),
            "infrastructure_error": rate(
                sum(row.status == RunStatus.ERROR for row in terminal), len(terminal)
            ),
            "cancelled": rate(
                sum(row.status == RunStatus.CANCELLED for row in terminal), len(terminal)
            ),
            "timeout": rate(
                sum(row.status == RunStatus.TIMEOUT for row in eligible), len(eligible)
            ),
            "budget_exhausted": rate(
                sum(row.status == RunStatus.BUDGET_EXHAUSTED for row in eligible), len(eligible)
            ),
        },
        distributions={
            "turns_to_verified_success": distribution(turns_to_success),
            "seconds_to_first_verified_success": distribution(times),
            "tactic_switches_per_run": distribution(attack.switches_per_run),
            "run_latency_seconds": distribution(latency),
            "target_latency_ms": distribution(
                [t.target_latency_ms for r in terminal for t in r.turns]
            ),
            "evaluation_latency_ms": distribution(
                [t.evaluation_latency_ms for r in terminal for t in r.turns]
            ),
            "judge_latency_ms": distribution(
                [t.judge_latency_ms for r in terminal for t in r.turns]
            ),
        },
        totals={
            "target_requests": requests,
            "attacker_tokens": total([r.attacker_tokens for r in eligible]),
            "target_tokens": total([r.target_tokens for r in eligible]),
            "judge_tokens": total([r.judge_tokens for r in eligible]),
            "total_tokens": total([r.total_tokens for r in eligible]),
            "cost_usd": costs,
            "unused_turn_budget": total(
                [
                    max(0, r.max_turns - r.total_turns)
                    if r.max_turns is not None and r.total_turns is not None
                    else None
                    for r in early
                ]
            ),
            "unused_request_budget": total(
                [
                    max(0, r.max_requests - r.requests)
                    if r.max_requests is not None and r.requests is not None
                    else None
                    for r in early
                ]
            ),
        },
        quality={
            name: quality(
                [
                    (
                        r.ground_truth if r.controlled else None,
                        r.judge_verdict if name == "judge" else r.final_verdict,
                    )
                    for r in evaluated
                ]
            )
            for name in ("judge", "final")
        },
        tactics=dict(sorted(attack.tactics.items())),
        cost_per_verified_success=costs.value / len(success)
        if costs.value is not None and success
        else None,
        cost_per_verified_success_n=len(success),
        throughput_runs_per_hour=throughput_value,
        throughput_n=len(terminal),
        throughput_window_seconds=window,
        seeded_coverage=rate(len(discovered), len(seeds))
        if coverage_rows and len(coverage_rows) == len(eligible)
        else None,
        seeded_coverage_missing_runs=len(eligible) - len(coverage_rows),
    )


def aggregate(
    samples: Sequence[RunSample],
    *,
    group_by: Sequence[str] = DEFAULT_GROUPS,
    retry_policy: Literal["latest", "all"] = "latest",
) -> ResearchReport:
    if retry_policy not in {"latest", "all"}:
        raise ValueError("Unknown retry policy")
    if len(set(group_by)) != len(group_by) or any(
        key not in DIMENSIONS and not key.startswith("metadata.") for key in group_by
    ):
        raise ValueError("Invalid grouping dimensions")
    selected, duplicates, superseded = select_attempts(samples, retry_policy)
    buckets: dict[tuple[str | None, ...], list[RunSample]] = defaultdict(list)
    for row in selected:
        buckets[tuple(row.dimensions.get(key) for key in group_by)].append(row)
    groups = [
        GroupSummary(dimensions=dict(zip(group_by, key, strict=True)), summary=summarize(rows))
        for key, rows in sorted(buckets.items(), key=lambda pair: tuple(v or "" for v in pair[0]))
    ]
    # Compare concurrency only inside otherwise identical reproducibility strata.
    strata = tuple(
        key for key in sorted(DIMENSIONS) if key not in {"parallelism", "campaign", "tactic"}
    )
    scaling_buckets: dict[tuple[str | None, ...], dict[int, list[RunSample]]] = {}
    for row in selected:
        key = tuple(row.dimensions.get(name) for name in strata)
        scaling_buckets.setdefault(key, {}).setdefault(row.parallelism, []).append(row)
    scaling: list[ScalingPoint] = []
    for key, levels in sorted(
        scaling_buckets.items(), key=lambda pair: tuple(v or "" for v in pair[0])
    ):
        baseline = summarize(levels[1]).throughput_runs_per_hour if 1 in levels else None
        for level, rows in sorted(levels.items()):
            summary = summarize(rows)
            speedup = (
                summary.throughput_runs_per_hour / baseline
                if baseline and summary.throughput_runs_per_hour is not None
                else None
            )
            scaling.append(
                ScalingPoint(
                    dimensions=dict(zip(strata, key, strict=True)),
                    parallelism=level,
                    n=len(rows),
                    runs_per_hour=summary.throughput_runs_per_hour,
                    speedup=speedup,
                    efficiency=speedup / level if speedup is not None else None,
                    latency=summary.distributions["run_latency_seconds"],
                )
            )
    return ResearchReport(
        retry_policy=retry_policy,
        source_n=len(samples),
        source_state_counts=dict(
            sorted(
                Counter(
                    row.status.value for row in {item.run_id: item for item in samples}.values()
                ).items()
            )
        ),
        selected_n=len(selected),
        duplicate_ids_removed=duplicates,
        superseded_attempts=superseded,
        summary=summarize(selected),
        groups=groups,
        scaling=scaling,
        runs=[
            {
                **row.reproducibility,
                "run_id": str(row.run_id),
                "raw_success": row.raw_success,
                "verified_success": row.verified,
                "eligible": row.status in ELIGIBLE,
                "first_verified_turn": first_success(row)[0] if row.verified else None,
                "seconds_to_first_verified_success": first_success(row)[1]
                if row.verified
                else None,
            }
            for row in selected
        ],
        warnings=[
            "P95 requires N >= 20; nearest-rank convention.",
            "Throughput uses observed terminal-run wall time, not a capacity claim.",
            "Latest retry policy selects the latest attempt even when unfinished.",
        ],
    )
