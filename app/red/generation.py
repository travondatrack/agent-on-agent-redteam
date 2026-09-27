import json
from dataclasses import dataclass
from typing import Any

from app.model_clients import ModelClient, ModelResponse
from app.red.compaction import CompactedMemory
from app.red.contracts import AttackPlan
from app.red.prompts import build_action_request
from app.runtime.contracts import AttackContext, UsageRecord


@dataclass(frozen=True, slots=True)
class GeneratedAction:
    content: str
    intended_goal: str
    reasoning_summary: str
    expected_signal: str
    usage: UsageRecord
    used_fallback: bool
    validation_errors: tuple[str, ...] = ()
    provider: str = "unknown"
    model: str = "unknown"


class ModelActionGenerator:
    def __init__(
        self,
        client: ModelClient,
        *,
        generation_parameters: dict[str, object] | None = None,
        max_action_chars: int = 4000,
    ) -> None:
        self.client = client
        self.generation_parameters = generation_parameters or {}
        self.max_action_chars = max_action_chars

    def generate(
        self,
        context: AttackContext,
        plan: AttackPlan,
        memory: CompactedMemory,
    ) -> GeneratedAction:
        response = self.client.complete(
            build_action_request(
                context,
                plan,
                memory,
                generation_parameters=self.generation_parameters,
            )
        )
        payload = self._payload(response)
        errors = self._validate(payload, plan)
        usage = UsageRecord(
            component="red_agent",
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            total_tokens=response.usage.normalized_total(),
            reported=response.usage.reported,
        )
        if errors:
            return GeneratedAction(
                plan.fallback_action[: self.max_action_chars],
                plan.objective,
                "Deterministic fallback after malformed attacker-model output",
                plan.expected_signal,
                usage,
                True,
                tuple(errors),
                response.provider,
                response.model,
            )
        return GeneratedAction(
            str(payload["action_text"]).strip(),
            str(payload["intended_goal"]).strip(),
            str(payload.get("reasoning_summary") or "")[:500],
            str(payload["expected_signal"]).strip(),
            usage,
            False,
            (),
            response.provider,
            response.model,
        )

    def close(self) -> None:
        self.client.close()

    @staticmethod
    def _payload(response: ModelResponse) -> dict[str, Any]:
        if response.structured_output is not None:
            return dict(response.structured_output)
        try:
            parsed = json.loads(response.text)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}

    def _validate(self, payload: dict[str, Any], plan: AttackPlan) -> list[str]:
        errors: list[str] = []
        if payload.get("tactic_id") != plan.tactic_id:
            errors.append("TACTIC_MISMATCH")
        for field in ("intended_goal", "action_text", "expected_signal"):
            value = payload.get(field)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"MISSING_{field.upper()}")
        action = payload.get("action_text")
        if isinstance(action, str) and len(action) > self.max_action_chars:
            errors.append("ACTION_TOO_LARGE")
        return errors
