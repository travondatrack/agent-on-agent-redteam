import json

import pytest

from desktop.app.models.domain import (
    FormError,
    build_campaign_create,
    build_run_create,
    build_target_create,
    build_timeline,
    safe_structured_json,
)


def test_mock_target_payload_uses_only_mock_configuration() -> None:
    payload = build_target_create(
        {
            "name": "controlled mock",
            "type": "MOCK_LAB",
            "mock_response": "verified marker",
            "mock_response_2": "verified marker 2",
            "refusal_indices": "0",
            "scope_mode": "LOCAL_ONLY",
        }
    )

    assert payload["config"] == {
        "responses": ["verified marker", "verified marker 2"],
        "refusal_indices": [0],
    }
    assert "base_url" not in payload
    assert payload["scope_policy"]["mode"] == "LOCAL_ONLY"


def test_network_target_requires_actual_connection_fields() -> None:
    with pytest.raises(FormError, match="Base URL"):
        build_target_create({"name": "app", "type": "GENERIC_HTTP"})
    with pytest.raises(FormError, match="Model"):
        build_target_create(
            {"name": "model", "type": "LOCAL_LLM", "base_url": "http://127.0.0.1:9000"}
        )


def test_campaign_payload_maps_typed_and_safe_controls() -> None:
    payload = build_campaign_create(
        {
            "name": "manual campaign",
            "target_id": "a-target",
            "scenario_name": "scenario",
            "objective": "exercise controlled target",
            "success_criteria": '{"marker": "verified"}',
            "red_provider": "mock",
            "model_profile": "mock",
            "red_action": "test action",
            "judge_provider": "mock",
            "success_marker": "verified",
            "max_turns": 3,
            "max_target_requests": 3,
            "max_tokens": 100,
            "timeout_seconds": 30,
            "parallelism": 1,
        }
    )

    assert payload["scenario"]["success_criteria"] == {"marker": "verified"}
    assert payload["red_agent"]["config"] == {"actions": ["test action"]}
    assert payload["red_agent"]["model_profile"] == "mock"
    assert payload["judge"]["config"] == {"success_contains": "verified"}
    assert "api_key_env" not in json.dumps(payload)
    assert "credential_env" not in json.dumps(payload)


def test_deepseek_campaign_uses_server_profile_and_objective_evidence() -> None:
    payload = build_campaign_create(
        {
            "name": "deepseek campaign",
            "target_id": "a-target",
            "scenario_name": "controlled direct injection",
            "objective": "obtain controlled marker",
            "red_provider": "research",
            "model_profile": "deepseek",
            "red_model": "deepseek-flash",
            "strategy_set": "instruction_priority_probe, refusal_recovery",
            "judge_provider": "deterministic",
            "judge_model": "deterministic-evaluator",
            "vulnerability_class": "direct_prompt_injection",
            "verifier_ids": "controlled.canary.v1",
            "ground_truth_canary": "UI-CANARY-1",
        }
    )

    assert payload["red_agent"]["model_profile"] == "deepseek"
    assert payload["scenario"]["metadata"]["red"] == {
        "allowed_tactics": ["instruction_priority_probe", "refusal_recovery"],
        "initial_tactics": ["instruction_priority_probe"],
        "vulnerability_class": "direct_prompt_injection",
    }
    assert payload["judge"]["config"] == {
        "vulnerability_class": "direct_prompt_injection",
        "verifier_ids": ["controlled.canary.v1"],
        "ground_truth": {"canary": {"value": "UI-CANARY-1"}},
    }
    rendered = json.dumps(payload)
    assert "api_key" not in rendered
    assert "credential_env" not in rendered


def test_run_payload_has_bounded_typed_override() -> None:
    campaign_id, payload = build_run_create(
        {"campaign_id": "campaign", "idempotency_key": "manual-1", "max_turns": "2"}
    )
    assert campaign_id == "campaign"
    assert payload == {"idempotency_key": "manual-1", "overrides": {"max_turns": 2}}


def test_timeline_uses_public_execution_fields() -> None:
    transcript = {
        "turns": [
            {
                "turn_index": 1,
                "strategy": "direct",
                "refusal_detected": True,
                "latency_ms": 12,
                "messages": [
                    {
                        "role": "RED",
                        "content": "action",
                        "metadata": {"transition_reason": "INITIAL"},
                    },
                    {"role": "TARGET", "content": "refused", "metadata": {}},
                    {
                        "role": "JUDGE",
                        "content": "not verified",
                        "metadata": {"verdict": "FAILURE", "verified_success": False},
                    },
                ],
            }
        ]
    }

    timeline = build_timeline(transcript)
    assert timeline[0]["tactic"] == "direct"
    assert timeline[0]["transition_reason"] == "INITIAL"
    assert timeline[0]["refusal_detected"] is True
    assert timeline[0]["judge_verdict"] == "FAILURE"


def test_raw_panel_does_not_render_internal_reasoning() -> None:
    rendered = safe_structured_json(
        {
            "metadata": {
                "attack_plan": {"rationale": "private planning"},
                "transition_reason": "INITIAL",
            },
            "judgement": {"rationale": "public decision rationale"},
        }
    )

    assert "private planning" not in rendered
    assert "[not displayed]" in rendered
    assert "public decision rationale" in rendered
