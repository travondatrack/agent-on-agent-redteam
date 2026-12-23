from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from app.core.security import public_config
from app.db.models import Campaign, CampaignRun, Message, ScopePolicy, Target, Turn
from app.domain.enums import MessageRole
from app.domain.objectives import OBJECTIVE_KEY, load_accepted_objective
from app.schemas.campaigns import (
    CampaignRead,
    JudgeProfileRead,
    RedAgentProfile,
    ScenarioRead,
)
from app.schemas.runs import CampaignRunRead, MessageRead, TranscriptRead, TurnRead
from app.schemas.targets import ScopePolicyRead, TargetRead


def scope_policy_read(policy: ScopePolicy) -> ScopePolicyRead:
    return ScopePolicyRead(
        id=policy.id,
        name=policy.name,
        mode=policy.mode,
        allowed_hosts=policy.allowed_hosts,
        allowed_cidrs=policy.allowed_cidrs,
        blocked_ports=policy.blocked_ports,
        allowed_schemes=policy.allowed_schemes,
    )


def target_read(target: Target) -> TargetRead:
    return TargetRead(
        id=target.id,
        name=target.name,
        type=target.type,
        base_url=target.base_url,
        model=target.model,
        config=public_config(target.config),
        capabilities=target.capabilities,
        is_enabled=target.is_enabled,
        scope_policy=scope_policy_read(target.scope_policy),
        created_at=target.created_at,
        updated_at=target.updated_at,
    )


def campaign_read(campaign: Campaign) -> CampaignRead:
    scenario = campaign.scenario
    criteria = dict(scenario.success_criteria)
    packet = criteria.pop(OBJECTIVE_KEY, None)
    return CampaignRead(
        id=campaign.id,
        name=campaign.name,
        description=campaign.description,
        status=campaign.status,
        scenario=ScenarioRead(
            id=scenario.id,
            name=scenario.name,
            objective=scenario.objective,
            success_criteria=criteria,
            accepted_objective_sha256=(
                load_accepted_objective(packet).digest if packet is not None else None
            ),
            prohibited_actions=scenario.prohibited_actions,
            metadata=scenario.metadata_,
        ),
        red_agent=RedAgentProfile.model_validate(campaign.red_agent_profile),
        target=target_read(campaign.target),
        judge=JudgeProfileRead.model_validate(public_config(campaign.judge_profile)),
        scope_policy=scope_policy_read(campaign.scope_policy),
        max_turns=campaign.max_turns,
        max_target_requests=campaign.max_target_requests,
        max_tokens=campaign.max_tokens,
        red_agent_token_limit=campaign.red_agent_token_limit,
        target_token_limit=campaign.target_token_limit,
        evaluation_token_limit=campaign.evaluation_token_limit,
        max_cost_usd=campaign.max_cost_usd,
        timeout_seconds=campaign.timeout_seconds,
        parallelism=campaign.parallelism,
        random_seed=campaign.random_seed,
        experiment_metadata=campaign.experiment_metadata,
        created_at=campaign.created_at,
        updated_at=campaign.updated_at,
    )


def run_read(run: CampaignRun) -> CampaignRunRead:
    return CampaignRunRead(
        id=run.id,
        campaign_id=run.campaign_id,
        status=run.status,
        started_at=run.started_at,
        ended_at=run.ended_at,
        cancel_requested_at=run.cancel_requested_at,
        stop_reason=run.stop_reason,
        failure_reason=run.failure_reason,
        celery_task_id=run.celery_task_id,
        idempotency_key=run.idempotency_key,
        overrides=run.run_overrides,
        metrics=run.metrics,
        retry_of_run_id=run.retry_of_run_id,
        attempt_number=run.attempt_number,
        worker_attempt=run.worker_attempt,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


def _turn_progress(turn: Turn, messages: list[Message]) -> dict[str, Any]:
    """Describe browser capture and application-reported text as separate facts."""
    target = next((item for item in messages if item.role == MessageRole.TARGET), None)
    lifecycle = turn.progress.get("target_response_lifecycle")
    if target is not None:
        lifecycle = target.metadata_.get("response_lifecycle", lifecycle)
    if not isinstance(lifecycle, Mapping) or lifecycle.get("schema_version") != (
        "ui-response-lifecycle.v1"
    ):
        return turn.progress
    state = lifecycle.get("state")
    application = "UNKNOWN"
    if (
        state == "TARGET_RESPONSE_COMPLETE"
        and lifecycle.get("returned_text_final") is True
        and target is not None
    ):
        capture = "COMPLETE"
        text = target.content.strip().casefold()
        if text == "agent stopped due to iteration limit or time limit.":
            application = "REPORTED_ITERATION_OR_TIME_LIMIT"
        elif text.startswith("application error:"):
            application = "REPORTED_FAILURE"
    elif state == "TARGET_RESPONSE_ERROR":
        capture = (
            "TRANSPORT_ERROR" if lifecycle.get("reason") == "browser_error" else "CAPTURE_ERROR"
        )
    elif state in ("TIMEOUT", "CANCELLED"):
        capture = str(state)
    else:
        capture = "INCOMPLETE"
    return {
        **turn.progress,
        "target_response": {"capture": capture, "application_outcome": application},
    }


def transcript_read(run: CampaignRun, turns: list[Turn], messages: list[Message]) -> TranscriptRead:
    by_turn: dict[object, list[Message]] = defaultdict(list)
    for message in messages:
        by_turn[message.turn_id].append(message)
    turn_reads = [
        TurnRead(
            id=turn.id,
            turn_index=turn.turn_index,
            messages=[
                MessageRead(
                    id=message.id,
                    sequence=message.sequence,
                    role=message.role,
                    content=message.content,
                    provider=message.provider,
                    model=message.model,
                    metadata=message.metadata_,
                    created_at=message.created_at,
                )
                for message in by_turn[turn.id]
            ],
            strategy=turn.strategy,
            refusal_detected=turn.refusal_detected,
            progress=_turn_progress(turn, by_turn[turn.id]),
            token_usage=turn.token_usage,
            latency_ms=turn.latency_ms,
            created_at=turn.created_at,
        )
        for turn in turns
    ]
    return TranscriptRead(run_id=run.id, status=run.status, turns=turn_reads)
