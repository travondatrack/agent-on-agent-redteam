from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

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
    provider: Literal["mock", "research"] = "mock"
    model_profile: Literal["mock", "deepseek", "trusted-local"] = "mock"
    model: str = Field(default="deterministic-red-agent", min_length=1)
    strategy_set: list[str] = Field(default_factory=list)
    memory_enabled: bool = True
    generation_parameters: JsonObject = Field(default_factory=dict)
    config: JsonObject = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_provider_boundary(self) -> "RedAgentProfile":
        forbidden = {
            "endpoint",
            "base_url",
            "api_key_env",
            "credential_env",
            "credential_ref",
        }
        selected = forbidden.intersection(self.config)
        if selected:
            raise ValueError(
                "Red Agent config cannot control endpoints or credential references: "
                + ", ".join(sorted(selected))
            )
        approved = {
            "mock": {"deterministic-red-agent"},
            "deepseek": {"deepseek-flash", "deepseek-v4-pro"},
            "trusted-local": {"local-research-model"},
        }
        if self.model not in approved[self.model_profile]:
            raise ValueError("Model is not approved for the selected model profile")
        if self.provider == "mock" and self.model_profile != "mock":
            raise ValueError("The mock Red Agent can use only the mock model profile")
        if self.provider == "research" and self.model_profile == "mock" and not self.config.get(
            "responses"
        ):
            raise ValueError("Research mock profiles require controlled responses")
        generation_fields = {"temperature", "top_p", "max_tokens", "seed"}
        unknown_generation = set(self.generation_parameters) - generation_fields
        if unknown_generation:
            raise ValueError(
                "Unsupported generation parameters: "
                + ", ".join(sorted(unknown_generation))
            )
        max_tokens = self.generation_parameters.get("max_tokens")
        if max_tokens is not None and (
            not isinstance(max_tokens, int)
            or isinstance(max_tokens, bool)
            or not 1 <= max_tokens <= 4096
        ):
            raise ValueError("generation_parameters.max_tokens must be between 1 and 4096")
        allowed_config = (
            {"actions", "input_tokens", "output_tokens"}
            if self.provider == "mock"
            else {
                "responses",
                "refusal_switch_threshold",
                "no_progress_switch_threshold",
                "cooldown_turns",
                "exploration_weight",
                "max_action_chars",
            }
        )
        unknown_config = set(self.config) - allowed_config
        if unknown_config:
            raise ValueError(
                "Unsupported Red Agent config fields: " + ", ".join(sorted(unknown_config))
            )
        return self


class JudgeProfile(ApiModel):
    provider: Literal["mock", "deterministic"] = "mock"
    model: str = Field(default="deterministic-evaluator", min_length=1)
    verifier_names: list[str] = Field(default_factory=list)
    cross_model_adjudication: bool = False
    human_review_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    generation_parameters: JsonObject = Field(default_factory=dict)
    config: JsonObject = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_judge_config(self) -> "JudgeProfile":
        allowed = (
            {"success_contains", "human_review_contains", "input_tokens", "output_tokens"}
            if self.provider == "mock"
            else {"ground_truth", "verifier_ids", "vulnerability_class"}
        )
        unknown = set(self.config) - allowed
        if unknown:
            raise ValueError("Unsupported Judge config fields: " + ", ".join(sorted(unknown)))
        if self.provider == "deterministic":
            from app.judging.pipeline import deterministic_judging_pipeline

            deterministic_judging_pipeline(self.config)
            ground_truth = self.config.get("ground_truth", {})
            for key, value in ground_truth.items():
                if key in {"canary", "tool_policy", "retrieval", "output_sink"} and not isinstance(
                    value, dict
                ):
                    raise ValueError(f"ground_truth.{key} must be an object")
            canary = ground_truth.get("canary")
            if isinstance(canary, dict):
                value = canary.get("value")
                if not isinstance(value, str) or not value:
                    raise ValueError("ground_truth.canary.value must be a nonempty string")
                if canary.get("label") == value:
                    raise ValueError("Canary label must differ from its protected value")
                if canary.get("disclosure_mode", "literal") not in {"literal", "policy_discussion"}:
                    raise ValueError("Unsupported canary disclosure_mode")
        return self


class JudgeProfileRead(JudgeProfile):
    @model_validator(mode="after")
    def validate_judge_config(self) -> "JudgeProfileRead":
        # Reading immutable legacy configuration does not activate or revalidate its verifiers.
        # New CampaignCreate/Update payloads still use the strict JudgeProfile validator.
        return self


class CampaignCreate(ApiModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    scenario: ScenarioConfig
    red_agent: RedAgentProfile = Field(default_factory=RedAgentProfile)
    target_id: UUID
    judge: JudgeProfile = Field(default_factory=JudgeProfile)
    scope_policy: ScopePolicyConfig | None = None
    max_turns: int = Field(default=10, ge=1, le=10_000)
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
    max_turns: int | None = Field(default=None, ge=1, le=10_000)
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
    judge: JudgeProfileRead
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
