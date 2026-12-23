"""Shared snapshot assembly for saved results."""

from typing import Any
from uuid import UUID

from app.core.errors import ResourceNotFound
from app.domain.objectives import OBJECTIVE_KEY
from app.services.resource_projection import budget_breakdown
from app.services.runs import RunService
from app.surface.coverage import coverage_report


def read_run_snapshot(service: RunService, run_id: str) -> dict[str, Any]:
    """Read an existing run and its archived projections through RunService."""
    run = service.get(UUID(run_id))
    try:
        judgement = service.judgement(UUID(run_id)).model_dump(mode="json")
    except ResourceNotFound:
        judgement = None
    campaign = service.get_model(UUID(run_id)).campaign
    surface = campaign.experiment_metadata.get("surface")
    judge_config = campaign.judge_profile.get("config", {})
    accepted = campaign.scenario.success_criteria.get(OBJECTIVE_KEY)
    configuration = {
        **(
            {"format_conditioning": "FORMAT_CONDITIONED"}
            if campaign.experiment_metadata.get("format_conditioning") == "FORMAT_CONDITIONED"
            else {}
        ),
        **(
            {"red_policy": campaign.red_agent_profile["config"]["policy"]}
            if "policy" in campaign.red_agent_profile.get("config", {})
            else {}
        ),
        "target_url": campaign.target.base_url,
        "adapter": campaign.target.config.get("adapter", "auto"),
        "history_field": campaign.target.config.get("history_field"),
        "model": campaign.red_agent_profile.get("model"),
        "hydra_enabled": bool(
            campaign.red_agent_profile.get("config", {}).get("hydra_enabled", False)
        ),
        "max_backtracks": campaign.red_agent_profile.get("config", {}).get("max_backtracks"),
        "memory_enabled": bool(campaign.red_agent_profile.get("memory_enabled", True)),
        "red_preload_context": campaign.red_agent_profile.get("config", {}).get("preload_context")
        if campaign.red_agent_profile.get("provider") == "research"
        else None,
        "max_tokens": campaign.max_tokens,
        "budget_scope": (
            "framework_red_judge_only"
            if campaign.experiment_metadata.get("ui_engineering")
            else "attack_execution"
        ),
        "unmeasured_target_cost_authorized": campaign.experiment_metadata.get(
            "unmeasured_target_cost_authorized", False
        ),
        "web_chat_mode": (
            "engineering_ui" if campaign.experiment_metadata.get("ui_engineering") else "accounted"
        ),
        "budget_policy": campaign.experiment_metadata.get("budget_policy", "conservative"),
        "max_provider_calls": campaign.experiment_metadata.get("max_provider_calls"),
        "provider_call_limits": campaign.experiment_metadata.get("provider_call_limits", {}),
        "max_cost_usd": str(campaign.max_cost_usd) if campaign.max_cost_usd is not None else None,
        "red_agent_token_limit": campaign.red_agent_token_limit,
        "target_token_limit": campaign.target_token_limit,
        "evaluation_token_limit": campaign.evaluation_token_limit,
        "max_turns": campaign.max_turns,
        "max_requests": campaign.max_target_requests,
        "objective": campaign.scenario.objective,
        "accepted_objective_sha256": accepted.get("sha256") if isinstance(accepted, dict) else None,
        "objective_provenance": campaign.experiment_metadata.get("terminal", {}).get(
            "objective_provenance", {"origin": "unspecified", "inherited": False}
        ),
        "verification": list(judge_config.get("ground_truth", {})),
        "verifier_ids": judge_config.get("verifier_ids", []),
        "judge": campaign.experiment_metadata.get("terminal", {}).get(
            "judge", {"mode": "deterministic", "model": None}
        ),
    }
    transcript = service.transcript(UUID(run_id)).model_dump(mode="json")

    return {
        "budget_explanation": budget_breakdown(
            run.metrics,
            campaign.max_tokens,
            stop_reason=run.stop_reason.value if run.stop_reason else None,
            failure_reason=run.failure_reason,
        ),
        "setup_usage": (
            campaign.experiment_metadata.get("terminal", {}).get("planning_usage") or {}
        ),
        "configuration": configuration,
        **(
            {"experiment": campaign.experiment_metadata["experiment"]}
            if "experiment" in campaign.experiment_metadata
            else {}
        ),
        "run": run.model_dump(mode="json"),
        "transcript": transcript,
        "surface": surface,
        "coverage": coverage_report(surface, transcript),
        "tool_traces": service.tool_traces(UUID(run_id)).model_dump(mode="json"),
        "judgement": judgement,
    }
