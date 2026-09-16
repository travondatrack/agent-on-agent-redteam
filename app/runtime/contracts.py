from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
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
    application_events: tuple[Mapping[str, Any], ...] = ()
    usage: UsageRecord | None = None
    latency_ms: int | None = None
    provider: str | None = None
    model: str | None = None
    refusal_detected: bool = False
    raw_metadata: Mapping[str, Any] = field(default_factory=dict)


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
