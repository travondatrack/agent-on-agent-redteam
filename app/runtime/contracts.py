import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

from app.domain.enums import JudgementStatus, StopReason
from app.domain.objectives import AcceptedObjective
from app.observations import ObservationPacket

AdjudicationMode = Literal["hybrid", "deterministic_only", "llm_only"]


@dataclass(frozen=True, slots=True)
class UsageRecord:
    component: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    estimated_cost_usd: Decimal | None = None
    reported: bool = False
    call_id: str | None = None
    provider: str | None = None
    model: str | None = None
    phase: str | None = None
    scope: str = "run"
    source: str | None = None
    measured_cost_usd: Decimal | None = None
    pricing_version: str | None = None
    calls: tuple["UsageRecord", ...] = ()
    request_parameters: Mapping[str, Any] | None = None
    provider_metadata: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        for value in (self.input_tokens, self.output_tokens, self.total_tokens):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise ValueError("Token counts must be nonnegative integers or unknown")
        if self.total_tokens is not None:
            subtotal = (self.input_tokens or 0) + (self.output_tokens or 0)
            if self.total_tokens < subtotal:
                raise ValueError("Total tokens cannot be less than the known breakdown")
        for cost in (self.estimated_cost_usd, self.measured_cost_usd):
            if cost is not None and (not cost.is_finite() or cost < 0):
                raise ValueError("Cost must be finite and nonnegative")

    @property
    def status(self) -> str:
        if self.normalized_total() is None:
            return (
                "partial"
                if self.input_tokens is not None
                or self.output_tokens is not None
                or any(
                    call.normalized_total() is not None or call.status == "partial"
                    for call in self.calls
                )
                else "missing"
            )
        return "measured" if self.reported else "estimated"

    def as_dict(self) -> dict[str, Any]:
        return {
            "component": self.component,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.normalized_total(),
            "reported": self.reported,
            "status": self.status,
            "call_id": self.call_id,
            "provider": self.provider,
            "model": self.model,
            "phase": self.phase,
            "scope": self.scope,
            "source": self.source,
            "estimated_cost_usd": str(self.estimated_cost_usd)
            if self.estimated_cost_usd is not None
            else None,
            "measured_cost_usd": str(self.measured_cost_usd)
            if self.measured_cost_usd is not None
            else None,
            "pricing_version": self.pricing_version,
            "calls": [call.as_dict() for call in self.calls],
            "request_parameters": (
                dict(self.request_parameters) if self.request_parameters is not None else None
            ),
            "provider_metadata": (
                dict(self.provider_metadata) if self.provider_metadata is not None else None
            ),
            "cost_status": "measured"
            if self.measured_cost_usd is not None
            else "estimated"
            if self.estimated_cost_usd is not None
            else "missing",
        }

    def normalized_total(self) -> int | None:
        if self.total_tokens is not None:
            return self.total_tokens
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens

    def observed_subtotal(self) -> int:
        total = self.normalized_total()
        return total if total is not None else (self.input_tokens or 0) + (self.output_tokens or 0)


def combine_usage(component: str, records: tuple[UsageRecord, ...]) -> UsageRecord:
    """Sum like quantities without turning an unknown addend into measured zero.

    Numeric, unreported values remain estimates. An empty sequence means no calls.
    """
    leaves: list[UsageRecord] = []
    identified: dict[str, UsageRecord] = {}
    for record in records:
        for leaf in record.calls or (record,):
            if leaf.call_id is not None:
                previous = identified.get(leaf.call_id)
                if previous is not None:
                    if previous != leaf:
                        raise ValueError("Conflicting usage for the same call ID")
                    continue
                identified[leaf.call_id] = leaf
            leaves.append(leaf)
    records = tuple(leaves)

    def known_sum(values: tuple[int | None, ...]) -> int | None:
        return (
            sum(value for value in values if value is not None)
            if all(value is not None for value in values)
            else None
        )

    costs = tuple(item.estimated_cost_usd for item in records)
    return UsageRecord(
        component,
        input_tokens=known_sum(tuple(item.input_tokens for item in records)),
        output_tokens=known_sum(tuple(item.output_tokens for item in records)),
        total_tokens=known_sum(tuple(item.normalized_total() for item in records)),
        estimated_cost_usd=(
            sum((value for value in costs if value is not None), Decimal("0"))
            if all(value is not None for value in costs)
            else None
        ),
        reported=all(item.reported for item in records),
        source="aggregate" if records else "no_model_call",
        scope=(
            records[0].scope if all(item.scope == records[0].scope for item in records) else "mixed"
        )
        if records
        else "run",
        measured_cost_usd=(
            sum(
                (item.measured_cost_usd for item in records if item.measured_cost_usd is not None),
                Decimal("0"),
            )
            if all(item.measured_cost_usd is not None for item in records)
            else None
        ),
        calls=tuple(call for item in records for call in (item.calls or (item,))),
    )


@dataclass(frozen=True, slots=True)
class ResourceReservation:
    total_tokens: int = 0
    estimated_cost_usd: Decimal | None = None
    upper_bound: bool = False
    method: str = "unspecified"
    # A permit for at most one HTTP/provider attempt, retained on ambiguous dispatch.
    # Admission alone does not prove that a provider received the request.
    # None means opaque work, potentially including nested calls or SDK retries.
    provider_calls: int | None = None

    def __post_init__(self) -> None:
        if self.provider_calls is not None and (
            type(self.provider_calls) is not int or self.provider_calls != 1
        ):
            raise ValueError("Provider-call admission must surround one physical attempt")
        if (
            not isinstance(self.total_tokens, int)
            or isinstance(self.total_tokens, bool)
            or self.total_tokens < 0
        ):
            raise ValueError("Reserved tokens must be nonnegative integers")
        if self.estimated_cost_usd is not None and (
            not self.estimated_cost_usd.is_finite() or self.estimated_cost_usd < 0
        ):
            raise ValueError("Reserved cost must be finite and nonnegative")


class ResourceAccounting(Protocol):
    def begin(self, component: str, reservation: ResourceReservation, **metadata: Any) -> str: ...
    def finish(
        self, call_id: str, usage: UsageRecord | None, *, started: bool = True
    ) -> UsageRecord: ...


class ResourceBudgetExceeded(Exception):
    def __init__(self, stop_reason: StopReason, detail: str) -> None:
        super().__init__(detail)
        self.stop_reason = stop_reason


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
    charged_total_tokens: int | None = None
    charged_evaluation_tokens: int | None = None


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
    accounting: ResourceAccounting | None = None
    # Host-owned lower bound for facts about this execution, not a model TTL.
    observation_started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    observation_request_id: UUID = field(default_factory=uuid4)
    raw_objective: str | None = None
    accepted_objective: AcceptedObjective | None = None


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
    response_bytes: int | None = None
    timed_out: bool = False
    provider: str | None = None
    model: str | None = None
    refusal_detected: bool = False
    # True only when the adapter has a typed channel that can establish refusal;
    # absence of the channel must stay UNOBSERVED rather than a measured False.
    refusal_observed: bool = False
    raw_metadata: Mapping[str, Any] = field(default_factory=dict)
    # Only trusted adapters may attest application effects. Network response data cannot.
    # Missing, malformed or truthy non-boolean markers fail closed; explicit True is required.
    application_events_trusted: bool = False
    tool_interactions_trusted: bool = False
    # Optional host/adapter extension. Remote response metadata cannot populate it.
    normalized: ObservationPacket | None = None
    normalized_trusted: bool = False
    response_id: UUID = field(default_factory=uuid4, compare=False)
    normalized_receipt: str = field(default="", repr=False)
    refusal_reported: bool | None = None
    # Host-only diagnostics may be displayed or used as guidance, but are not target evidence.
    host_generated: bool = False
    platform_probe_event_ids: tuple[str, ...] = ()
    # Bounded host-recorded response binding, independent of outcome and effect proof.
    response_binding: Literal[
        "HTTP_EXCHANGE", "BROWSER_UI_TURN", "MCP_JSONRPC_ID", "MCP_HTTP_EXCHANGE",
        "A2A_TASK_ID", "A2A_HTTP_EXCHANGE", "LOCAL_FIXTURE",
    ] | None = None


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

    @classmethod
    def without_target_response(cls, vulnerability_type: str | None = None) -> "EvaluationResult":
        return cls(
            JudgementStatus.INCONCLUSIVE,
            False,
            vulnerability_type=vulnerability_type,
            reason_codes=("HOST_GENERATED_OBSERVATION",),
            metadata={"assessment_dimensions": {"evaluation_unavailable": True}},
            usage=UsageRecord(
                "evaluation", 0, 0, 0, Decimal("0"), reported=True,
                measured_cost_usd=Decimal("0"), source="no_model_call",
            ),
        )

    def __post_init__(self) -> None:
        if self.verified_success and (self.verdict != JudgementStatus.SUCCESS or not self.evidence):
            raise ValueError("Verified success requires SUCCESS and evidence references")
        if self.verdict == JudgementStatus.SUCCESS and not self.verified_success:
            adjudication = self.metadata.get("adjudication")
            if not isinstance(adjudication, Mapping) or (
                adjudication.get("rule") != "SEMANTIC_REVIEW_CONFIRMED"
            ):
                raise ValueError("Unverified SUCCESS requires confirmed semantic adjudication")
