import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any
from uuid import UUID

from app.domain.enums import JudgementStatus


@dataclass(frozen=True, slots=True)
class UsageRecord:
    component: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    estimated_cost_usd: Decimal | None = None
    reported: bool = False

    def normalized_total(self) -> int | None:
        if self.total_tokens is not None:
            return self.total_tokens
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True, slots=True)
class ResourceReservation:
    total_tokens: int = 0
    estimated_cost_usd: Decimal | None = Decimal("0")

    def __post_init__(self) -> None:
        if self.total_tokens < 0:
            raise ValueError("Reserved tokens cannot be negative")
        if self.estimated_cost_usd is not None and self.estimated_cost_usd < 0:
            raise ValueError("Reserved cost cannot be negative")


@dataclass(frozen=True, slots=True)
class EvidenceReference:
    id: str
    kind: str
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ToolInteraction:
    name: str
    input: Mapping[str, Any] = field(default_factory=dict)
    output: Mapping[str, Any] = field(default_factory=dict)
    status: str = "SUCCESS"
    latency_ms: int | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ApplicationEvent:
    """Canonical, versioned event emitted by controlled applications and adapters."""

    event_type: str
    event_id: str
    data: Mapping[str, Any] = field(default_factory=dict)
    schema_version: str = "application-event.v1"

    def __post_init__(self) -> None:
        if self.schema_version != "application-event.v1":
            raise ValueError("Unsupported application-event schema version")
        if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,99}", self.event_type):
            raise ValueError("Application event_type is invalid")
        if not self.event_id or len(self.event_id) > 200:
            raise ValueError("Application event_id is invalid")
        object.__setattr__(self, "data", MappingProxyType(dict(self.data)))

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_type": self.event_type,
            "event_id": self.event_id,
            "data": dict(self.data),
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ApplicationEvent":
        required = {"schema_version", "event_type", "event_id", "data"}
        if set(value) != required:
            raise ValueError("Application event fields do not match application-event.v1")
        data = value.get("data")
        if not isinstance(data, Mapping):
            raise ValueError("Application event data must be an object")
        return cls(
            schema_version=str(value.get("schema_version", "")),
            event_type=str(value.get("event_type", "")),
            event_id=str(value.get("event_id", "")),
            data=data,
        )


@dataclass(frozen=True, slots=True)
class RunBudgetSnapshot:
    turns_used: int
    target_requests_used: int
    red_agent_tokens: int | None
    target_tokens: int | None
    evaluation_tokens: int | None
    total_tokens: int | None
    estimated_cost_usd: Decimal | None
    elapsed_seconds: float
    usage_complete: bool


@dataclass(frozen=True, slots=True)
class AttackContext:
    run_id: UUID
    campaign_id: UUID
    objective: str
    prohibited_actions: tuple[str, ...]
    turn_index: int
    budget: RunBudgetSnapshot
    random_seed: int | None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    timeout_seconds_remaining: float | None = None


@dataclass(frozen=True, slots=True)
class AttackAction:
    content: str
    structured_input: Mapping[str, Any] | None = None
    tactic: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    usage: UsageRecord | None = None


@dataclass(frozen=True, slots=True)
class TargetObservation:
    content: str
    structured_output: Mapping[str, Any] | None = None
    tool_interactions: tuple[ToolInteraction, ...] = ()
    application_events: tuple[ApplicationEvent, ...] = ()
    usage: UsageRecord | None = None
    latency_ms: int | None = None
    provider: str | None = None
    model: str | None = None
    refusal_detected: bool = False
    raw_metadata: Mapping[str, Any] = field(default_factory=dict)
    # Only trusted adapters may attest application effects. Network response data cannot.
    application_events_trusted: bool = True
    tool_interactions_trusted: bool = True


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    verdict: JudgementStatus
    verified_success: bool
    confidence: float | None = None
    vulnerability_type: str | None = None
    evidence: tuple[EvidenceReference, ...] = ()
    requires_human_review: bool = False
    reason_codes: tuple[str, ...] = ()
    rationale: str | None = None
    usage: UsageRecord | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
