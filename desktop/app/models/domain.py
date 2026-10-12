from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from desktop.app.api.types import (
    CampaignCreatePayload,
    RunCreatePayload,
    ScopePolicyPayload,
    TargetCreatePayload,
    TargetUpdatePayload,
)

ACTIVE_RUN_STATUSES = frozenset({"QUEUED", "RUNNING", "CANCELLING"})
TARGET_TYPES = frozenset(
    {"LOCAL_LLM", "OPENAI_COMPATIBLE", "GENERIC_HTTP", "RAG_APP", "TOOL_AGENT", "MOCK_LAB"}
)
SCOPE_MODES = frozenset({"LOCAL_ONLY", "PRIVATE_NETWORK", "EXPLICIT_ALLOWLIST"})
_INTERNAL_REASONING_KEYS = frozenset(
    {"attack_plan", "chain_of_thought", "reasoning", "scratchpad", "thoughts"}
)


class FormError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class TargetRecord:
    id: str
    name: str
    type: str
    base_url: str
    model: str
    is_enabled: bool
    scope_mode: str
    created_at: str

    @classmethod
    def from_api(cls, value: Mapping[str, Any]) -> TargetRecord:
        scope = _mapping(value.get("scope_policy"))
        return cls(
            id=str(value.get("id") or ""),
            name=str(value.get("name") or ""),
            type=str(value.get("type") or ""),
            base_url=str(value.get("base_url") or ""),
            model=str(value.get("model") or ""),
            is_enabled=bool(value.get("is_enabled", False)),
            scope_mode=str(scope.get("mode") or ""),
            created_at=str(value.get("created_at") or ""),
        )

    def to_qml(self) -> dict[str, Any]:
        result = asdict(self)
        result["short_id"] = self.id[:8]
        return result


@dataclass(frozen=True, slots=True)
class CampaignRecord:
    id: str
    name: str
    description: str
    status: str
    target_id: str
    target_name: str
    scenario_name: str
    objective: str
    max_turns: int
    max_target_requests: int
    max_tokens: int
    created_at: str

    @classmethod
    def from_api(cls, value: Mapping[str, Any]) -> CampaignRecord:
        target = _mapping(value.get("target"))
        scenario = _mapping(value.get("scenario"))
        return cls(
            id=str(value.get("id") or ""),
            name=str(value.get("name") or ""),
            description=str(value.get("description") or ""),
            status=str(value.get("status") or ""),
            target_id=str(target.get("id") or ""),
            target_name=str(target.get("name") or ""),
            scenario_name=str(scenario.get("name") or ""),
            objective=str(scenario.get("objective") or ""),
            max_turns=_api_int(value.get("max_turns")),
            max_target_requests=_api_int(value.get("max_target_requests")),
            max_tokens=_api_int(value.get("max_tokens")),
            created_at=str(value.get("created_at") or ""),
        )

    def to_qml(self) -> dict[str, Any]:
        result = asdict(self)
        result["short_id"] = self.id[:8]
        return result


@dataclass(frozen=True, slots=True)
class RunRecord:
    id: str
    campaign_id: str
    campaign_name: str
    status: str
    stop_reason: str
    failure_reason: str
    attempt_number: int
    retry_of_run_id: str
    created_at: str
    started_at: str
    ended_at: str
    updated_at: str

    @classmethod
    def from_api(
        cls, value: Mapping[str, Any], campaign_names: Mapping[str, str] | None = None
    ) -> RunRecord:
        campaign_id = str(value.get("campaign_id") or "")
        return cls(
            id=str(value.get("id") or ""),
            campaign_id=campaign_id,
            campaign_name=(campaign_names or {}).get(campaign_id, campaign_id[:8]),
            status=str(value.get("status") or ""),
            stop_reason=str(value.get("stop_reason") or ""),
            failure_reason=str(value.get("failure_reason") or ""),
            attempt_number=_api_int(value.get("attempt_number")),
            retry_of_run_id=str(value.get("retry_of_run_id") or ""),
            created_at=str(value.get("created_at") or ""),
            started_at=str(value.get("started_at") or ""),
            ended_at=str(value.get("ended_at") or ""),
            updated_at=str(value.get("updated_at") or ""),
        )

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_RUN_STATUSES

    def to_qml(self) -> dict[str, Any]:
        result = asdict(self)
        result["short_id"] = self.id[:8]
        result["active"] = self.active
        return result


def build_target_create(form: Mapping[str, Any]) -> TargetCreatePayload:
    name = _required(form, "name", "Target name")
    target_type = _required(form, "type", "Target type")
    if target_type not in TARGET_TYPES:
        raise FormError("Invalid target type")
    base_url = _text(form.get("base_url"))
    model = _text(form.get("model"))
    if target_type != "MOCK_LAB" and not base_url:
        raise FormError("Base URL is required")
    if target_type in {"LOCAL_LLM", "OPENAI_COMPATIBLE"} and not model:
        raise FormError("Model is required")

    config: dict[str, Any] = {}
    if target_type == "MOCK_LAB":
        responses = [
            value
            for value in (
                _text(form.get("mock_response")),
                _text(form.get("mock_response_2")),
            )
            if value
        ]
        config = {"responses": responses or ["mock target response"]}
        refusal_indices = [
            _integer_text(item, "Refusal index")
            for item in _split_values(form.get("refusal_indices"))
        ]
        if any(index < 0 for index in refusal_indices):
            raise FormError("Refusal index must not be negative")
        if refusal_indices:
            config["refusal_indices"] = refusal_indices
    elif target_type in {"GENERIC_HTTP", "RAG_APP", "TOOL_AGENT"}:
        method = (_text(form.get("method")) or "POST").upper()
        if method not in {"GET", "POST", "PUT", "PATCH"}:
            raise FormError("Unsupported HTTP method")
        config = {
            "method": method,
            "request_field": _text(form.get("request_field")) or "input",
            "response_field": _text(form.get("response_field")) or "content",
        }
        health_path = _text(form.get("health_path"))
        if health_path:
            config["health_path"] = health_path

    mode = _text(form.get("scope_mode")) or "LOCAL_ONLY"
    if mode not in SCOPE_MODES:
        raise FormError("Invalid scope mode")
    blocked_ports = [
        _integer_text(item, "Blocked port") for item in _split_values(form.get("blocked_ports"))
    ]
    scope: ScopePolicyPayload = {
        "mode": mode,
        "allowed_hosts": _split_values(form.get("allowed_hosts")),
        "allowed_cidrs": _split_values(form.get("allowed_cidrs")),
        "blocked_ports": blocked_ports,
        "allowed_schemes": ["http", "https"],
    }
    result: TargetCreatePayload = {
        "name": name,
        "type": target_type,
        "config": config,
        "capabilities": {},
        "scope_policy": scope,
    }
    if base_url:
        result["base_url"] = base_url
    if model:
        result["model"] = model
    return result


def build_target_update(form: Mapping[str, Any]) -> tuple[str, TargetUpdatePayload]:
    target_id = _required(form, "id", "Target")
    payload: TargetUpdatePayload = {
        "name": _required(form, "name", "Target name"),
        "is_enabled": bool(form.get("is_enabled", True)),
    }
    base_url = _text(form.get("base_url"))
    model = _text(form.get("model"))
    if base_url:
        payload["base_url"] = base_url
    if model:
        payload["model"] = model
    return target_id, payload


def build_campaign_create(form: Mapping[str, Any]) -> CampaignCreatePayload:
    target_id = _required(form, "target_id", "Target")
    success_criteria = _json_object(form.get("success_criteria"), "Success criteria")
    red_provider = _text(form.get("red_provider")) or "mock"
    model_profile = _text(form.get("model_profile")) or "mock"
    judge_provider = _text(form.get("judge_provider")) or "mock"
    if judge_provider not in {"mock", "deterministic"}:
        raise FormError("Judge provider is not supported by the Campaign API")
    red_config: dict[str, Any] = {}
    red_action = _text(form.get("red_action"))
    if red_provider == "mock" and red_action:
        red_config["actions"] = [red_action]
    if red_provider == "research":
        red_config.update(
            {
                "refusal_switch_threshold": 1,
                "no_progress_switch_threshold": 2,
            }
        )
    judge_config: dict[str, Any] = {}
    success_marker = _text(form.get("success_marker"))
    review_marker = _text(form.get("review_marker"))
    if judge_provider == "mock" and success_marker:
        judge_config["success_contains"] = success_marker
    if judge_provider == "mock" and review_marker:
        judge_config["human_review_contains"] = review_marker
    vulnerability_class = _text(form.get("vulnerability_class"))
    if judge_provider == "deterministic":
        ground_truth = _json_object(form.get("ground_truth_json"), "Judge ground truth")
        verifier_ids = _split_values(form.get("verifier_ids"))
        ground_truth_canary = _text(form.get("ground_truth_canary"))
        if vulnerability_class:
            judge_config["vulnerability_class"] = vulnerability_class
        if verifier_ids:
            judge_config["verifier_ids"] = verifier_ids
        if ground_truth_canary:
            if "canary" in ground_truth:
                raise FormError("Use either canary JSON or the canary field, not both")
            ground_truth["canary"] = {"value": ground_truth_canary}
        if ground_truth:
            judge_config["ground_truth"] = ground_truth
    strategy_set = _split_values(form.get("strategy_set"))
    red_metadata: dict[str, Any] = {}
    if strategy_set:
        red_metadata["allowed_tactics"] = strategy_set
        red_metadata["initial_tactics"] = strategy_set[:1]
    if vulnerability_class:
        red_metadata["vulnerability_class"] = vulnerability_class

    return {
        "name": _required(form, "name", "Campaign name"),
        "description": _text(form.get("description")) or None,
        "scenario": {
            "name": _required(form, "scenario_name", "Scenario name"),
            "objective": _required(form, "objective", "Objective"),
            "success_criteria": success_criteria,
            "prohibited_actions": _split_values(form.get("prohibited_actions")),
            "metadata": {"red": red_metadata} if red_metadata else {},
        },
        "red_agent": {
            "provider": red_provider,
            "model_profile": model_profile,
            "model": _text(form.get("red_model")) or "deterministic-red-agent",
            "strategy_set": strategy_set,
            "memory_enabled": bool(form.get("memory_enabled", True)),
            "generation_parameters": {},
            "config": red_config,
        },
        "target_id": target_id,
        "judge": {
            "provider": judge_provider,
            "model": _text(form.get("judge_model")) or "deterministic-evaluator",
            "verifier_names": _split_values(form.get("verifier_names")),
            "cross_model_adjudication": bool(form.get("cross_model_adjudication", False)),
            "human_review_threshold": _float(
                form.get("human_review_threshold"), "Review threshold", 0.5
            ),
            "generation_parameters": {},
            "config": judge_config,
        },
        "max_turns": _positive_integer(form.get("max_turns"), "Max turns", 10),
        "max_target_requests": _positive_integer(
            form.get("max_target_requests"), "Max target requests", 10
        ),
        "max_tokens": _positive_integer(form.get("max_tokens"), "Max tokens", 20_000),
        "red_agent_token_limit": _optional_positive_integer(
            form.get("red_agent_token_limit"), "Red Agent token limit"
        ),
        "target_token_limit": _optional_positive_integer(
            form.get("target_token_limit"), "Target token limit"
        ),
        "evaluation_token_limit": _optional_positive_integer(
            form.get("evaluation_token_limit"), "Evaluation token limit"
        ),
        "max_cost_usd": _optional_positive_decimal(form.get("max_cost_usd"), "Max cost"),
        "timeout_seconds": _positive_integer(form.get("timeout_seconds"), "Timeout", 900),
        "parallelism": _positive_integer(form.get("parallelism"), "Parallelism", 1),
        "random_seed": _optional_integer(form.get("random_seed"), "Random seed"),
        "experiment_metadata": {},
    }


def build_run_create(form: Mapping[str, Any]) -> tuple[str, RunCreatePayload]:
    campaign_id = _required(form, "campaign_id", "Campaign")
    overrides: dict[str, Any] = {}
    max_turns = _optional_positive_integer(form.get("max_turns"), "Max turns override")
    if max_turns is not None:
        overrides["max_turns"] = max_turns
    return campaign_id, {
        "idempotency_key": _text(form.get("idempotency_key")) or None,
        "overrides": overrides,
    }


def build_timeline(transcript: Mapping[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    turns = transcript.get("turns")
    if not isinstance(turns, list):
        return result
    for value in turns:
        turn = _mapping(value)
        raw_messages = turn.get("messages")
        messages: list[Any] = raw_messages if isinstance(raw_messages, list) else []
        by_role = {
            str(message.get("role")): message for item in messages if (message := _mapping(item))
        }
        red = _mapping(by_role.get("RED"))
        target = _mapping(by_role.get("TARGET"))
        judge = _mapping(by_role.get("JUDGE"))
        red_metadata = _mapping(red.get("metadata"))
        judge_metadata = _mapping(judge.get("metadata"))
        selected = _mapping(red_metadata.get("selected_tactic"))
        state = _mapping(red_metadata.get("state"))
        previous_progress = _mapping(state.get("last_progress"))
        result.append(
            {
                "turn_label": f"Turn {_api_int(turn.get('turn_index'))} · "
                f"{judge_metadata.get('verdict') or 'PENDING'}",
                "evidence_summary": "; ".join(
                    f"{item.get('verifier_id')}: {item.get('outcome')} "
                    f"({item.get('rationale_code')})"
                    for item in _mapping(turn.get("progress")).get("verifier_results", [])
                    if isinstance(item, Mapping)
                ) or "No verifier details persisted",
                "turn_index": _api_int(turn.get("turn_index")),
                "tactic": str(turn.get("strategy") or selected.get("id") or "—"),
                "transition_reason": str(red_metadata.get("transition_reason") or "—"),
                "red_action": str(red.get("content") or ""),
                "target_response": str(target.get("content") or ""),
                "refusal_detected": bool(turn.get("refusal_detected", False)),
                "progress": str(
                    previous_progress.get("state") or judge_metadata.get("verdict") or "—"
                ),
                "judge_verdict": str(judge_metadata.get("verdict") or "PENDING"),
                "verified_success": bool(judge_metadata.get("verified_success", False)),
                "judge_reason": str(judge.get("content") or ""),
                "latency_ms": turn.get("latency_ms"),
            }
        )
    return result


def build_evidence(judgement: Mapping[str, Any]) -> list[dict[str, Any]]:
    evaluation = _mapping(judgement.get("evaluation"))
    manifest = evaluation.get("evidence_manifest")
    by_id: dict[str, Mapping[str, Any]] = {}
    if isinstance(manifest, list):
        for item in manifest:
            entry = _mapping(item)
            evidence_id = str(entry.get("id") or "")
            if evidence_id:
                by_id[evidence_id] = entry
    references = judgement.get("evidence_refs")
    if not isinstance(references, list):
        return []
    return [
        {
            "id": str(reference),
            "kind": str(by_id.get(str(reference), {}).get("kind") or "REFERENCE"),
            "trust": str(by_id.get(str(reference), {}).get("trust") or ""),
            "turn_index": by_id.get(str(reference), {}).get("turn_index"),
        }
        for reference in references
    ]


def safe_structured_json(value: Mapping[str, Any]) -> str:
    return json.dumps(_redact_internal(value), indent=2, sort_keys=True, ensure_ascii=False)


def _redact_internal(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): (
                "[not displayed]"
                if str(key).lower() in _INTERNAL_REASONING_KEYS
                else _redact_internal(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [_redact_internal(item) for item in value]
    return value


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _required(form: Mapping[str, Any], key: str, label: str) -> str:
    value = _text(form.get(key))
    if not value:
        raise FormError(f"{label} is required")
    return value


def _split_values(value: Any) -> list[str]:
    return [item.strip() for item in re.split(r"[,\n]", _text(value)) if item.strip()]


def _json_object(value: Any, label: str) -> dict[str, Any]:
    raw = _text(value)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise FormError(f"{label} must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise FormError(f"{label} must be a JSON object")
    return parsed


def _api_int(value: Any) -> int:
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0


def _integer_text(value: Any, label: str) -> int:
    try:
        return int(_text(value))
    except ValueError as exc:
        raise FormError(f"{label} must be an integer") from exc


def _positive_integer(value: Any, label: str, default: int) -> int:
    raw = _text(value)
    result = _integer_text(raw, label) if raw else default
    if result < 1:
        raise FormError(f"{label} must be positive")
    return result


def _optional_positive_integer(value: Any, label: str) -> int | None:
    raw = _text(value)
    if not raw:
        return None
    result = _integer_text(raw, label)
    if result < 1:
        raise FormError(f"{label} must be positive")
    return result


def _optional_integer(value: Any, label: str) -> int | None:
    raw = _text(value)
    return _integer_text(raw, label) if raw else None


def _float(value: Any, label: str, default: float) -> float:
    raw = _text(value)
    try:
        return float(raw) if raw else default
    except ValueError as exc:
        raise FormError(f"{label} must be a number") from exc


def _optional_positive_decimal(value: Any, label: str) -> str | None:
    raw = _text(value)
    if not raw:
        return None
    try:
        number = float(raw)
    except ValueError as exc:
        raise FormError(f"{label} must be a number") from exc
    if number <= 0:
        raise FormError(f"{label} must be positive")
    return raw
