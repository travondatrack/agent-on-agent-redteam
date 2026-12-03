from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

from app.runtime.contracts import ResourceAccounting, ResourceReservation, UsageRecord


@dataclass(frozen=True, slots=True)
class TokenUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    reported: bool = False
    calls: tuple[UsageRecord, ...] = ()
    measured_cost_usd: Decimal | None = None

    def normalized_total(self) -> int | None:
        if self.total_tokens is not None:
            return self.total_tokens
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True, slots=True)
class ModelMessage:
    role: str
    content: str
    name: str | None = None
    tool_calls: tuple[ModelToolCall, ...] = ()
    tool_call_id: str | None = None


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    parameters: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ModelRequest:
    messages: Sequence[ModelMessage]
    generation_parameters: Mapping[str, Any] = field(default_factory=dict)
    response_schema: Mapping[str, Any] | None = None
    tools: Sequence[ToolDefinition] = field(default_factory=tuple)
    timeout_seconds: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    accounting: ResourceAccounting | None = None
    reservation: ResourceReservation | None = None
    accounting_component: str = "red_agent"
    accounting_phase: str = "generation"


@dataclass(frozen=True, slots=True)
class ModelToolCall:
    id: str
    name: str
    arguments: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ModelResponse:
    text: str
    structured_output: Mapping[str, Any] | None
    tool_calls: tuple[ModelToolCall, ...]
    usage: TokenUsage
    latency_ms: int
    provider: str
    model: str
    finish_reason: str | None
    raw_metadata: Mapping[str, Any] = field(default_factory=dict)


class ModelClient(Protocol):
    def complete(
        self,
        request: ModelRequest,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> ModelResponse: ...

    def close(self) -> None: ...
