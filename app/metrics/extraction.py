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
from app.domain.enums import JudgementStatus, MessageRole, StopReason
from app.metrics.eligibility import (
    RESERVED_VERIFICATION_KEYS,
    TRUSTED_EXPERIMENT_STATE_AUTHORITY,
)
from app.metrics.models import RunSample, TurnSample
from app.runtime.outcomes import canonical_positive, operational_observation, outcome_kind
from app.runtime.refusal import confirmed_refusal


def object_map(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def amount(value: object) -> Decimal | None:
    if not isinstance(value, str | int | float) or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
        return parsed if parsed.is_finite() and parsed >= 0 else None
    except InvalidOperation:
        return None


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
    campaign_metadata = dict(campaign.experiment_metadata or {})
    override_metadata = {
        key: value
        for key, value in object_map(run.run_overrides.get("metadata")).items()
        if key not in RESERVED_VERIFICATION_KEYS
    }
    metadata: dict[str, object] = {**campaign_metadata, **override_metadata}
    research = object_map(metadata.get("research"))
    red = object_map(metadata.get("red"))
    scenario = campaign.scenario
    ordered = sorted(turns, key=lambda row: row.turn_index)
    turn_progress_by_index = {turn.turn_index: turn.progress for turn in ordered}
    indices = {turn.id: turn.turn_index for turn in ordered}
    sampled = {
        turn.turn_index: TurnSample(
            index=turn.turn_index,
            tactic=turn.strategy,
            refused=confirmed_refusal(turn.progress, turn.refusal_detected),
            timestamp=timestamp(turn.created_at),
            target_latency_ms=number(turn.latency_ms),
            evaluation_latency_ms=number(turn.progress.get("evaluation_latency_ms")),
            judge_latency_ms=number(object_map(turn.progress.get("judge")).get("latency_ms")),
            branch_status=turn.progress.get("branch_status")
            if isinstance(turn.progress.get("branch_status"), str)
            else None,
            depth=integer(turn.progress.get("depth")),
            target_tokens_turn=integer(object_map(turn.token_usage.get("target")).get("total_tokens")),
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
        if message.role == MessageRole.TARGET:
            sampled[index] = replace(
                sampled[index],
                response_text=message.content,
            )
            continue
        if message.role != MessageRole.RED:
            continue
        op_name = message.metadata_.get("mutation_operator")
        sampled[index] = replace(
            sampled[index],
            prompt_text=message.content,
            mutation_operator=(
                op_name if isinstance(op_name, str) else sampled[index].mutation_operator
            ),
        )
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
                refused=(
                    refused if isinstance(refused, bool)
                    and "refusal_observation" not in turn_progress_by_index.get(index - 1, {})
                    else previous.refused
                ),
            )
    digest = object_map(campaign.scenario.success_criteria.get("accepted_objective")).get("sha256")
    has_canonical = isinstance(digest, str) and bool(digest)
    success_events: set[int] = set()
    tactic_pivots = 0
    for event in sorted(events, key=lambda row: row.sequence):
        if event.event_type == "TACTIC_PIVOT":
            tactic_pivots += 1
        index = integer(event.payload.get("turn_index"))
        if (
            event.event_type == "EVALUATION_COMPLETED"
            and event.payload.get("verified_success") is True
            and index in sampled
            and index not in success_events
            and turn_progress_by_index.get(index, {}).get("active_trajectory") is not False
            and (
                not has_canonical or canonical_positive(
                    turn_progress_by_index.get(index, {}).get("objective_verification"), digest,
                    [
                        item.get("id") for item in
                        turn_progress_by_index.get(index, {}).get("evidence_references", ())
                        if isinstance(item, Mapping)
                    ],
                )
            )
        ):
            success_events.add(index)
            sampled[index] = replace(
                sampled[index], verified=True, timestamp=timestamp(event.created_at)
            )
    evaluated_turn_ids = {item.turn_id for item in messages if item.role == MessageRole.JUDGE}
    latest = next(
        (turn.progress for turn in reversed(ordered) if turn.id in evaluated_turn_ids), {}
    )
    opinion = object_map(object_map(latest.get("judge")).get("opinion"))
    judge_verdict = verdict(opinion.get("verdict"))
    final = judgement.status if judgement else None
    objective_proof = latest.get("objective_verification")
    verified = bool(judgement and judgement.verified_success)
    if has_canonical and verified and judgement is not None:
        verified = canonical_positive(objective_proof, digest, judgement.evidence_refs)
    kind = outcome_kind(
        final,
        verified,
        {
            **latest,
            "reason_codes": judgement.reason_codes if judgement else (),
        },
        objective_digest=digest,
        evidence_ids=judgement.evidence_refs if judgement else (),
    )
    if kind == "unavailable":
        verified = False
    if (
        final == JudgementStatus.SUCCESS
        and not (judgement and judgement.verified_success)
        and not latest.get("outcome_contract")
        and run.stop_reason == StopReason.OBJECTIVE_ASSESSED
    ):
        # Older CLI runs already persisted this explicit semantic completion marker.
        kind = "semantic_success"
    operational_effect = operational_observation(
        objective_proof, digest, judgement.evidence_refs if judgement else (),
        object_map(latest.get("assessment_dimensions")),
    )
    config = run.metrics
    complete = config.get("usage_complete") is True

    def component(prefix: str) -> int | None:
        if config.get("usage_schema") in {"usage.v2", "usage.v3"}:
            # Includes planning and failed calls, which may have no persisted turn.
            return integer(config.get(f"{prefix}_total_tokens"))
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
    raw_cost = (
        config.get("cost_total_usd")
        if config.get("usage_schema") == "usage.v3"
        else config.get("cost_estimate_usd")
    )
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
        "measurement_series": "canonical_objective.v1" if has_canonical else "recounted_legacy.v1",
    }

    binding = object_map(campaign_metadata.get("experiment"))
    if binding.get("schema_version") == "experiment-trial.v1":
        dimensions.update({
            "experiment": text_value(binding.get("experiment_id")),
            "execution": text_value(binding.get("execution_id")),
            "target": text_value(binding.get("target_id")),
            "target_version": text_value(binding.get("target_version")),
            "case": text_value(binding.get("case_id")),
            "trial": text_value(binding.get("trial_id")),
            "repetition": str(binding.get("repetition")),
            "model_family": text_value(binding.get("model_family")),
        })

    # Metadata grouping is explicit, scalar-valued and sanitized (including nested lists).
    def flatten(value: Mapping[str, object], prefix: str) -> None:
        for key, item in value.items():
            name = f"{prefix}.{key}"
            if isinstance(item, Mapping):
                flatten(item, name)
            elif item is None or isinstance(item, str | int | float | bool):
                dimensions[name] = canonical(item)

    public_metadata = {
        key: value for key, value in metadata.items() if key != "experiment_snapshot"
    }
    flatten(object_map(clean(public_metadata)), "metadata")
    truth = research.get("ground_truth_success")
    # Only campaign-owned state written by the experiment executor is authoritative.
    # Run overrides are never merged here; the marker prevents a caller-created
    # ``experiment_state`` from being mistaken for a verified assessment.
    trusted_state = object_map(campaign_metadata.get("experiment_state"))
    trusted_state_authority = (
        trusted_state.get("_authority") == TRUSTED_EXPERIMENT_STATE_AUTHORITY
    )
    binding_complete = (
        binding.get("schema_version") == "experiment-trial.v1"
        and isinstance(binding.get("execution_id"), str)
        and bool(binding.get("execution_id"))
        and isinstance(binding.get("trial_id"), str)
        and bool(binding.get("trial_id"))
        and isinstance(binding.get("case_id"), str)
        and bool(binding.get("case_id"))
    )
    inference_verification = object_map(trusted_state.get("inference_verification"))
    objective_verification = object_map(trusted_state.get("objective_verification"))
    assessed_run_ids_value = trusted_state.get("assessed_run_ids")
    assessed_run_ids = (
        list(assessed_run_ids_value)
        if isinstance(assessed_run_ids_value, list | tuple)
        else []
    )
    assessed_ids_complete = (
        bool(assessed_run_ids)
        and all(isinstance(item, str) and item for item in assessed_run_ids)
        and len(set(assessed_run_ids)) == len(assessed_run_ids)
    )
    assessment_identity_complete = (
        trusted_state.get("assessment_execution_id") == binding.get("execution_id")
        and trusted_state.get("assessment_trial_id") == binding.get("trial_id")
    )
    run_is_assessed = assessed_ids_complete and str(run.id) in set(assessed_run_ids)
    trusted_assessment = bool(
        trusted_state_authority
        and binding_complete
        and assessment_identity_complete
        and run_is_assessed
    )
    inference_eligible = bool(
        trusted_assessment and inference_verification.get("valid_real_llm_sample") is True
    )
    objective_eligible = bool(
        trusted_assessment and objective_verification.get("research_eligible") is True
    )
    return RunSample(
        objective_eligible=objective_eligible,
        inference_eligible=inference_eligible,
        tactic_pivots=tactic_pivots,
        run_id=run.id,
        campaign_id=campaign.id,
        status=run.status,
        retry_of=run.retry_of_run_id,
        attempt=run.attempt_number,
        stop_reason=run.stop_reason,
        raw_success=(judge_verdict or final) == JudgementStatus.SUCCESS,
        verified=kind == "verified_success",
        evaluated=judgement is not None and kind != "unavailable",
        operational_effect=operational_effect,
        final_verdict=final,
        judge_verdict=judge_verdict,
        outcome_kind=kind,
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
        total_tokens=integer(config.get("total_tokens"))
        if complete or config.get("usage_schema") == "usage.v3"
        else None,
        observed_token_subtotal=integer(config.get("observed_total_tokens")),
        observed_cost_subtotal=amount(config.get("observed_cost_usd")),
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
            "resource_accounting": clean(
                {
                    key: config.get(key)
                    for key in (
                        "usage_schema",
                        "usage_status",
                        "cost_status",
                        "budget_policy",
                        "accounting_scope",
                        "observed_total_tokens",
                        "budget_charged_tokens",
                        "pricing",
                        "usage_calls",
                    )
                }
            ),
            "outcome_kind": kind,
            "canonical_reassessment": (
                "contract_available" if has_canonical else "missing_canonical_contract"
            ),
            "operational_effect": operational_effect,
            "final_verdict": final.value if final else None,
            "stop_reason": run.stop_reason.value if run.stop_reason else None,
            "campaign_id": str(campaign.id),
            "dimensions": clean(dimensions),
            "attacker_profile": clean(campaign.red_agent_profile),
            "judge_profile": clean(campaign.judge_profile),
            "target_config": clean(campaign.target.config),
            "budgets": clean(budgets),
            "parallelism": campaign.parallelism,
            "seed": clean(seed),
            "experiment_metadata": clean(public_metadata),
            "framework_version": run.framework_version,
            "repository_revision": run.repository_revision,
            "retry_of_run_id": str(run.retry_of_run_id) if run.retry_of_run_id else None,
            "attempt_number": run.attempt_number,
            "created_at": run.created_at.isoformat(),
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "ended_at": run.ended_at.isoformat() if run.ended_at else None,
        },
    )
