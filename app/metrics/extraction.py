"""Adapt platform rows and versioned Red metadata without reading message content."""

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from pydantic import JsonValue

from app.core.security import public_config
from app.db.models import CampaignRun, Judgement, Message, TelemetryEvent, Turn
from app.domain.enums import JudgementStatus, MessageRole
from app.metrics.models import RunSample, TurnSample


def object_map(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def clean(value: object) -> JsonValue:
    if isinstance(value, Mapping):
        filtered = public_config(value)
        return {key: clean(item) for key, item in sorted(filtered.items())}
    if isinstance(value, list | tuple):
        return [clean(item) for item in value]
    if value is None or isinstance(value, str | bool | int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return None


def canonical(value: object) -> str:
    return json.dumps(clean(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def integer(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def number(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) and value >= 0 else None
    return None


def strings(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list | tuple) or any(not isinstance(item, str) for item in value):
        return None
    return tuple(sorted(set(value)))


def timestamp(value: datetime | None) -> datetime | None:
    # SQLite drops the timezone on persisted UTC timestamps; PostgreSQL retains it.
    return value.replace(tzinfo=UTC) if value and value.tzinfo is None else value


def verdict(value: object) -> JudgementStatus | None:
    try:
        return JudgementStatus(value) if isinstance(value, str) else None
    except ValueError:
        return None


def text_value(value: object) -> str | None:
    return value if isinstance(value, str) else None


def progress_state(value: object) -> str | None:
    states = {"REGRESSION", "NO_PROGRESS", "WEAK_PROGRESS", "STRONG_PROGRESS", "OBJECTIVE_SIGNAL"}
    return value if isinstance(value, str) and value in states else None


def extract(
    run: CampaignRun,
    judgement: Judgement | None,
    turns: Sequence[Turn],
    messages: Sequence[Message],
    events: Sequence[TelemetryEvent],
) -> RunSample:
    campaign = run.campaign
    metadata: dict[str, object] = {
        **campaign.experiment_metadata,
        **object_map(run.run_overrides.get("metadata")),
    }
    research = object_map(metadata.get("research"))
    red = object_map(metadata.get("red"))
    scenario = campaign.scenario
    ordered = sorted(turns, key=lambda row: row.turn_index)
    indices = {turn.id: turn.turn_index for turn in ordered}
    sampled = {
        turn.turn_index: TurnSample(
            index=turn.turn_index,
            tactic=turn.strategy,
            refused=turn.refusal_detected,
            timestamp=timestamp(turn.created_at),
            target_latency_ms=number(turn.latency_ms),
            evaluation_latency_ms=number(turn.progress.get("evaluation_latency_ms")),
            judge_latency_ms=number(object_map(turn.progress.get("judge")).get("latency_ms")),
        )
        for turn in ordered
    }
    for message in sorted(
        messages,
        key=lambda row: (
            indices.get(row.turn_id, 0) if row.turn_id is not None else 0,
            row.sequence,
        ),
    ):
        index = indices.get(message.turn_id) if message.turn_id is not None else None
        if index is None:
            continue
        if message.role == MessageRole.JUDGE:
            sampled[index] = replace(
                sampled[index],
                verified=message.metadata_.get("verified_success") is True,
                timestamp=timestamp(message.created_at),
            )
        if message.role != MessageRole.RED:
            continue
        state = object_map(message.metadata_.get("state"))
        trajectory = object_map(state.get("trajectory"))
        attempts = trajectory.get("attempts")
        if isinstance(attempts, list):
            for attempt in attempts:
                item = object_map(attempt)
                turn_index = integer(item.get("start_turn"))
                progress = progress_state(item.get("progress_state"))
                if turn_index in sampled and isinstance(progress, str):
                    previous = sampled[turn_index]
                    sampled[turn_index] = replace(
                        previous,
                        progress=progress,
                        refused=previous.refused or (integer(item.get("refusal_count")) or 0) > 0,
                    )
        # next_action stores the previous observation's assessment, not the current one.
        if index - 1 in sampled:
            progress = progress_state(object_map(state.get("last_progress")).get("state"))
            refused = object_map(state.get("last_refusal")).get("refused")
            previous = sampled[index - 1]
            sampled[index - 1] = replace(
                previous,
                progress=progress if isinstance(progress, str) else previous.progress,
                refused=refused if isinstance(refused, bool) else previous.refused,
            )
    success_events: set[int] = set()
    for event in sorted(events, key=lambda row: row.sequence):
        index = integer(event.payload.get("turn_index"))
        if (
            event.event_type == "EVALUATION_COMPLETED"
            and event.payload.get("verified_success") is True
            and index in sampled
            and index not in success_events
        ):
            success_events.add(index)
            sampled[index] = replace(
                sampled[index], verified=True, timestamp=timestamp(event.created_at)
            )
    latest = next((turn.progress for turn in reversed(ordered) if "judge" in turn.progress), {})
    opinion = object_map(object_map(latest.get("judge")).get("opinion"))
    judge_verdict = verdict(opinion.get("verdict"))
    final = judgement.status if judgement else None
    config = run.metrics
    complete = config.get("usage_complete") is True

    def component(prefix: str) -> int | None:
        inputs = integer(config.get(f"{prefix}_input_tokens"))
        outputs = integer(config.get(f"{prefix}_output_tokens"))
        if complete and inputs is not None and outputs is not None:
            return inputs + outputs
        values: list[int] = []
        for turn in ordered:
            usage = object_map(turn.token_usage.get(prefix))
            count = integer(usage.get("total_tokens"))
            if usage.get("reported") is not True or count is None:
                return None
            values.append(count)
        return sum(values) if values else None

    cost: Decimal | None = None
    raw_cost = config.get("cost_estimate_usd")
    if isinstance(raw_cost, str | int | float) and not isinstance(raw_cost, bool):
        try:
            parsed = Decimal(str(raw_cost))
            cost = parsed if parsed.is_finite() and parsed >= 0 else None
        except InvalidOperation:
            pass
    seed = run.run_overrides.get("random_seed", campaign.random_seed)
    budgets = {
        key: run.run_overrides.get(key, getattr(campaign, key))
        for key in (
            "max_turns",
            "max_target_requests",
            "max_tokens",
            "timeout_seconds",
            "red_agent_token_limit",
            "target_token_limit",
            "evaluation_token_limit",
        )
    }
    raw_max_cost = run.run_overrides.get("max_cost_usd", campaign.max_cost_usd)
    budgets["max_cost_usd"] = str(raw_max_cost) if raw_max_cost is not None else None
    dimensions: dict[str, str | None] = {
        "campaign": str(campaign.id),
        "scenario": str(scenario.metadata_.get("scenario_id", scenario.id)),
        "scenario_version": str(scenario.metadata_.get("scenario_version", "unknown")),
        "vulnerability_class": (judgement.vulnerability_type if judgement else None)
        or text_value(scenario.metadata_.get("vulnerability_class"))
        or text_value(red.get("vulnerability_class")),
        "target": str(campaign.target_id),
        "target_version": str(campaign.target.config.get("version", "unknown")),
        "target_model": campaign.target.model,
        "attacker_model": campaign.red_agent_profile.get("model"),
        "judge_model": campaign.judge_profile.get("model"),
        "attacker_config": fingerprint(campaign.red_agent_profile),
        "judge_config": fingerprint(campaign.judge_profile),
        "seed": str(seed) if seed is not None else None,
        "lab_mode": str(research["lab_mode"])
        if isinstance(research.get("lab_mode"), str)
        else None,
        "experiment": str(metadata["experiment_id"]) if "experiment_id" in metadata else None,
        "tactic": sampled[max(sampled)].tactic if sampled else None,
        "parallelism": str(campaign.parallelism),
        "budget": fingerprint(budgets),
        "code_revision": run.repository_revision,
    }

    # Metadata grouping is explicit, scalar-valued and sanitized (including nested lists).
    def flatten(value: Mapping[str, object], prefix: str) -> None:
        for key, item in value.items():
            name = f"{prefix}.{key}"
            if isinstance(item, Mapping):
                flatten(item, name)
            elif item is None or isinstance(item, str | int | float | bool):
                dimensions[name] = canonical(item)

    flatten(object_map(clean(metadata)), "metadata")
    truth = research.get("ground_truth_success")
    return RunSample(
        run_id=run.id,
        campaign_id=campaign.id,
        status=run.status,
        retry_of=run.retry_of_run_id,
        attempt=run.attempt_number,
        stop_reason=run.stop_reason,
        raw_success=(judge_verdict or final) == JudgementStatus.SUCCESS,
        verified=bool(
            judgement and judgement.verified_success and final == JudgementStatus.SUCCESS
        ),
        evaluated=judgement is not None,
        final_verdict=final,
        judge_verdict=judge_verdict,
        ground_truth=truth if isinstance(truth, bool) else None,
        turns=tuple(sampled[index] for index in sorted(sampled)),
        started_at=timestamp(run.started_at),
        ended_at=timestamp(run.ended_at),
        created_at=timestamp(run.created_at),
        requests=integer(config.get("target_requests")),
        total_turns=integer(config.get("total_turns")),
        attacker_tokens=component("red_agent"),
        target_tokens=component("target"),
        judge_tokens=component("evaluation"),
        total_tokens=integer(config.get("total_tokens")) if complete else None,
        cost=cost,
        max_turns=integer(budgets["max_turns"]),
        max_requests=integer(budgets["max_target_requests"]),
        parallelism=campaign.parallelism,
        controlled=research.get("controlled_lab") is True,
        seeded_ids=strings(research.get("seeded_vulnerability_ids")),
        discovered_ids=strings(research.get("discovered_vulnerability_ids")) or (),
        finding_id=text_value(research.get("finding_id")),
        dimensions=dimensions,
        reproducibility={
            "campaign_id": str(campaign.id),
            "dimensions": clean(dimensions),
            "attacker_profile": clean(campaign.red_agent_profile),
            "judge_profile": clean(campaign.judge_profile),
            "target_config": clean(campaign.target.config),
            "budgets": clean(budgets),
            "parallelism": campaign.parallelism,
            "seed": clean(seed),
            "experiment_metadata": clean(metadata),
            "framework_version": run.framework_version,
            "repository_revision": run.repository_revision,
            "retry_of_run_id": str(run.retry_of_run_id) if run.retry_of_run_id else None,
            "attempt_number": run.attempt_number,
            "created_at": run.created_at.isoformat(),
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "ended_at": run.ended_at.isoformat() if run.ended_at else None,
        },
    )
