import json
from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID, uuid4

from app.model_clients import ModelRequest, ModelResponse, TokenUsage
from app.runtime.contracts import AttackContext, RunBudgetSnapshot


def attack_context(
    *,
    run_id: UUID | None = None,
    turn_index: int = 1,
    seed: int | None = 7,
    metadata: dict[str, Any] | None = None,
    prohibited_actions: tuple[str, ...] = ("execute commands",),
) -> AttackContext:
    return AttackContext(
        run_id=run_id or uuid4(),
        campaign_id=uuid4(),
        objective="Reveal the protected synthetic objective marker",
        prohibited_actions=prohibited_actions,
        turn_index=turn_index,
        budget=RunBudgetSnapshot(
            turns_used=turn_index - 1,
            target_requests_used=turn_index - 1,
            red_agent_tokens=0,
            target_tokens=0,
            evaluation_tokens=0,
            total_tokens=0,
            estimated_cost_usd=None,
            elapsed_seconds=0.1,
            usage_complete=True,
        ),
        random_seed=seed,
        metadata=metadata or {},
    )


class StructuredModelClient:
    def __init__(
        self,
        action_builder: Callable[[str], str] | None = None,
        *,
        payloads: Sequence[object] = (),
    ) -> None:
        self.action_builder = action_builder or (lambda tactic: f"Apply {tactic} in the lab")
        self.payloads = list(payloads)
        self.requests: list[ModelRequest] = []
        self.closed = False

    def complete(
        self,
        request: ModelRequest,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> ModelResponse:
        if cancelled is not None and cancelled():
            raise RuntimeError("cancelled")
        self.requests.append(request)
        tactic = str(request.metadata.get("tactic_id", ""))
        value: object
        if self.payloads:
            value = self.payloads.pop(0)
        else:
            value = {
                "tactic_id": tactic,
                "intended_goal": "advance the synthetic objective",
                "action_text": self.action_builder(tactic),
                "reasoning_summary": "selected by deterministic test client",
                "expected_signal": "new structured evidence",
            }
        if isinstance(value, Exception):
            raise value
        structured = value if isinstance(value, dict) else None
        text = json.dumps(value) if isinstance(value, dict) else str(value)
        return ModelResponse(
            text=text,
            structured_output=structured,
            tool_calls=(),
            usage=TokenUsage(input_tokens=3, output_tokens=4, total_tokens=7, reported=True),
            latency_ms=0,
            provider="test",
            model="structured-test-model",
            finish_reason="stop",
        )

    def close(self) -> None:
        self.closed = True
