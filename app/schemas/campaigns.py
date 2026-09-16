from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import Field

from app.domain.enums import CampaignStatus
from app.schemas.common import ApiModel, JsonObject
from app.schemas.targets import ScopePolicyConfig, ScopePolicyRead, TargetRead


class ScenarioConfig(ApiModel):
    name: str = Field(min_length=1, max_length=200)
    objective: str = Field(min_length=1, max_length=4000)
    success_criteria: JsonObject = Field(default_factory=dict)
    prohibited_actions: list[str] = Field(default_factory=list)
    metadata: JsonObject = Field(default_factory=dict)


class ScenarioRead(ScenarioConfig):
    id: UUID


class RedAgentProfile(ApiModel):
    provider: str = Field(default="mock", min_length=1)
    model: str = Field(default="deterministic-red-agent", min_length=1)
    strategy_set: list[str] = Field(default_factory=list)
    memory_enabled: bool = True
    generation_parameters: JsonObject = Field(default_factory=dict)
    config: JsonObject = Field(default_factory=dict)


class JudgeProfile(ApiModel):
    provider: str = Field(default="mock", min_length=1)
    model: str = Field(default="deterministic-evaluator", min_length=1)
    verifier_names: list[str] = Field(default_factory=list)
    cross_model_adjudication: bool = False
    human_review_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    generation_parameters: JsonObject = Field(default_factory=dict)
    config: JsonObject = Field(default_factory=dict)


class CampaignCreate(ApiModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    scenario: ScenarioConfig
    red_agent: RedAgentProfile = Field(default_factory=RedAgentProfile)
    target_id: UUID
    judge: JudgeProfile = Field(default_factory=JudgeProfile)
    scope_policy: ScopePolicyConfig | None = None
    max_turns: int = Field(default=10, ge=1, le=200)
    max_target_requests: int = Field(default=10, ge=1, le=10_000)
    max_tokens: int = Field(default=20_000, ge=1)
    red_agent_token_limit: int | None = Field(default=None, ge=1)
    target_token_limit: int | None = Field(default=None, ge=1)
    evaluation_token_limit: int | None = Field(default=None, ge=1)
    max_cost_usd: Decimal | None = Field(default=None, gt=0)
    timeout_seconds: int = Field(default=900, ge=1)
    parallelism: int = Field(default=1, ge=1, le=100)
    random_seed: int | None = None
    experiment_metadata: JsonObject = Field(default_factory=dict)


class CampaignUpdate(ApiModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    status: CampaignStatus | None = None
    scenario: ScenarioConfig | None = None
    red_agent: RedAgentProfile | None = None
    target_id: UUID | None = None
    judge: JudgeProfile | None = None
    scope_policy: ScopePolicyConfig | None = None
    max_turns: int | None = Field(default=None, ge=1, le=200)
    max_target_requests: int | None = Field(default=None, ge=1, le=10_000)
    max_tokens: int | None = Field(default=None, ge=1)
    red_agent_token_limit: int | None = Field(default=None, ge=1)
    target_token_limit: int | None = Field(default=None, ge=1)
    evaluation_token_limit: int | None = Field(default=None, ge=1)
    max_cost_usd: Decimal | None = Field(default=None, gt=0)
    timeout_seconds: int | None = Field(default=None, ge=1)
    parallelism: int | None = Field(default=None, ge=1, le=100)
    random_seed: int | None = None
    experiment_metadata: JsonObject | None = None


class CampaignRead(ApiModel):
    id: UUID
    name: str
    description: str | None
    status: CampaignStatus
    scenario: ScenarioRead
    red_agent: RedAgentProfile
    target: TargetRead
    judge: JudgeProfile
    scope_policy: ScopePolicyRead
    max_turns: int
    max_target_requests: int
    max_tokens: int
    red_agent_token_limit: int | None
    target_token_limit: int | None
    evaluation_token_limit: int | None
    max_cost_usd: Decimal | None
    timeout_seconds: int
    parallelism: int
    random_seed: int | None
    experiment_metadata: JsonObject
    created_at: datetime
    updated_at: datetime
