from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import Field, StrictInt, field_validator, model_validator

from app.domain.enums import JudgementStatus, MessageRole, RunStatus, StopReason
from app.schemas.common import ApiModel, JsonObject


class RunOverrides(ApiModel):
    max_turns: StrictInt | None = Field(default=None, ge=1, le=10_000)
    max_target_requests: StrictInt | None = Field(default=None, ge=1, le=10_000)
    max_tokens: StrictInt | None = Field(default=None, ge=1)
    red_agent_token_limit: StrictInt | None = Field(default=None, ge=1)
    target_token_limit: StrictInt | None = Field(default=None, ge=1)
    evaluation_token_limit: StrictInt | None = Field(default=None, ge=1)
    max_cost_usd: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    target_request_timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    random_seed: StrictInt | None = None
    metadata: JsonObject = Field(default_factory=dict)

    @field_validator("metadata")
    @classmethod
    def reject_verification_metadata(cls, value: JsonObject) -> JsonObject:
        forbidden = {"experiment", "experiment_state"}
        if forbidden.intersection(value):
            raise ValueError(
                "Run override metadata cannot set experiment verification or binding state"
            )
        return value

    @model_validator(mode="before")
    @classmethod
    def reject_invalid_numbers(cls, value: object) -> object:
        if isinstance(value, dict):
            for name, item in value.items():
                if name not in {"random_seed", "metadata"} and (
                    item is None or isinstance(item, bool)
                ):
                    raise ValueError(f"Run override {name} must be a positive number")
                if name in {"timeout_seconds", "target_request_timeout_seconds"} and not isinstance(
                    item, int | float
                ):
                    raise ValueError(f"Run override {name} must be a number")
        return value


class CampaignRunCreate(ApiModel):
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=255)
    overrides: JsonObject = Field(default_factory=dict)

    @field_validator("overrides")
    @classmethod
    def validate_overrides(cls, value: JsonObject) -> JsonObject:
        RunOverrides.model_validate(value)
        return value


class CampaignRunRead(ApiModel):
    id: UUID
    campaign_id: UUID
    status: RunStatus
    started_at: datetime | None
    ended_at: datetime | None
    cancel_requested_at: datetime | None
    stop_reason: StopReason | None
    failure_reason: str | None
    celery_task_id: str | None
    idempotency_key: str | None
    overrides: JsonObject
    metrics: JsonObject
    retry_of_run_id: UUID | None
    attempt_number: int
    worker_attempt: int
    created_at: datetime
    updated_at: datetime


class RunActionResponse(ApiModel):
    run_id: UUID
    accepted: bool
    status: RunStatus


class MessageRead(ApiModel):
    id: UUID
    sequence: int
    role: MessageRole
    content: str
    provider: str | None
    model: str | None
    metadata: JsonObject = Field(default_factory=dict)
    created_at: datetime


class TurnRead(ApiModel):
    id: UUID
    turn_index: int
    messages: list[MessageRead]
    strategy: str | None
    refusal_detected: bool
    progress: JsonObject
    token_usage: JsonObject
    latency_ms: int | None
    created_at: datetime


class TranscriptRead(ApiModel):
    run_id: UUID
    status: RunStatus
    turns: list[TurnRead]


class ToolTraceRead(ApiModel):
    id: UUID
    turn_id: UUID | None
    tool_name: str
    input: JsonObject
    output: JsonObject
    status: str
    latency_ms: int | None
    error: str | None
    created_at: datetime


class ToolTraceListRead(ApiModel):
    run_id: UUID
    traces: list[ToolTraceRead]


class PersistedVerifierRead(ApiModel):
    verifier_id: str
    status: JudgementStatus
    confidence: float | None = None
    evidence: JsonObject = Field(default_factory=dict)
    details: JsonObject = Field(default_factory=dict)


class JudgementRead(ApiModel):
    run_id: UUID
    pending: bool
    status: JudgementStatus | None = None
    verified_success: bool = False
    vulnerability_type: str | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    rationale: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    reason_codes: list[str] = Field(default_factory=list)
    requires_human_review: bool = False
    usage: JsonObject = Field(default_factory=dict)
    evaluation: JsonObject = Field(default_factory=dict)
    judge_provider: str | None = None
    campaign_name: str | None = None
    target_name: str | None = None
    objective: str | None = None
    evaluation_turn_index: int | None = None
    evaluation_configuration: JsonObject = Field(default_factory=dict)
    verifier_results: list[PersistedVerifierRead] = Field(default_factory=list)
    application_events: list[JsonObject] = Field(default_factory=list)


class RunMetricsRead(ApiModel):
    run_id: UUID
    status: RunStatus
    final: bool
    total_turns: int = 0
    target_requests: int = 0
    red_agent_input_tokens: int | None = None
    red_agent_output_tokens: int | None = None
    target_input_tokens: int | None = None
    target_output_tokens: int | None = None
    evaluation_input_tokens: int | None = None
    evaluation_output_tokens: int | None = None
    total_tokens: int | None = None
    refusal_count: int = 0
    latency_ms_p50: int | None = None
    latency_ms_p95: int | None = None
    cost_estimate_usd: Decimal | None = None
    usage_complete: bool = True
