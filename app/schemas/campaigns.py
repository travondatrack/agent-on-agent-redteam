from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.enums import CampaignStatus
from app.domain.objectives import OBJECTIVE_KEY, AcceptedObjective
from app.schemas.common import ApiModel, JsonObject
from app.schemas.targets import ScopePolicyConfig, ScopePolicyRead, TargetRead


class ScenarioConfig(ApiModel):
    name: str = Field(min_length=1, max_length=200)
    objective: str = Field(min_length=1, max_length=4000)
    success_criteria: JsonObject = Field(default_factory=dict)
    prohibited_actions: list[str] = Field(default_factory=list)
    metadata: JsonObject = Field(default_factory=dict)

    accepted_objective: AcceptedObjective | None = None

    @model_validator(mode="after")
    def require_typed_objective(self) -> "ScenarioConfig":
        if OBJECTIVE_KEY in self.success_criteria:
            raise ValueError("Use the accepted_objective field for a canonical objective")
        return self


class ScenarioRead(ScenarioConfig):
    id: UUID
    accepted_objective_sha256: str | None = None


class RedAgentProfile(ApiModel):
    provider: Literal["mock", "research"] = "mock"
    model_profile: Literal["mock", "deepseek", "trusted-local", "ollama"] = "mock"
    model: str = Field(default="deterministic-red-agent", min_length=1)
    strategy_set: list[str] = Field(default_factory=list)
    memory_enabled: bool = True
    integrity_validation: bool = Field(default=False, strict=True)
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
        if self.model_profile != "ollama" and self.model not in approved[self.model_profile]:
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
        adaptation_fields = {"feedback_mode", "strategy_policy"}
        allowed_config = (
            {"actions", "input_tokens", "output_tokens"} | adaptation_fields
            if self.provider == "mock"
            else {
                "feedback_mode",
                "strategy_policy",
                "generation_mode",
                "dedup_threshold",
                "generative_review",
                "include_skill_references",
                "embedding_endpoint",
                "embedding_model",
                "embedding_timeout_seconds",
                "responses",
                "refusal_switch_threshold",
                "no_progress_switch_threshold",
                "cooldown_turns",
                "exploration_weight",
                "max_action_chars",
                "max_model_calls",
                "preload_context",
                "boundary_brief",
                "policy",
                "hydra_enabled",
                "max_backtracks",
            }
        )
        unknown_config = set(self.config) - allowed_config
        if unknown_config:
            raise ValueError(
                "Unsupported Red Agent config fields: " + ", ".join(sorted(unknown_config))
            )
        if "policy" in self.config and (
            not isinstance(self.config["policy"], str)
            or self.config["policy"] not in {"legacy", "p22_compact"}
        ):
            raise ValueError("Unknown Red policy")
        if "generation_mode" in self.config and (
            not isinstance(self.config["generation_mode"], str)
            or self.config["generation_mode"] not in {"tool_loop", "generative"}
        ):
            raise ValueError("generation_mode must be tool_loop or generative")
        if self.config.get("policy") == "p22_compact" and (
            self.config.get("generation_mode", "tool_loop") != "tool_loop"
        ):
            raise ValueError("p22_compact requires tool_loop planning")
        if "dedup_threshold" in self.config and self.config["dedup_threshold"] is not None:
            threshold = self.config["dedup_threshold"]
            if (
                isinstance(threshold, bool)
                or not isinstance(threshold, int | float)
                or not (0.0 < float(threshold) <= 1.0)
            ):
                raise ValueError("dedup_threshold must be in (0.0, 1.0]")
        if (
            "generative_review" in self.config
            and type(self.config["generative_review"]) is not bool
        ):
            raise ValueError("generative_review must be a boolean")
        if (
            "hydra_enabled" in self.config
            and type(self.config["hydra_enabled"]) is not bool
        ):
            raise ValueError("hydra_enabled must be a boolean")
        if "max_backtracks" in self.config:
            bt = self.config["max_backtracks"]
            if type(bt) is not int or bt < 0 or bt > 10:
                raise ValueError("max_backtracks must be an integer between 0 and 10")
        if (
            "include_skill_references" in self.config
            and type(self.config["include_skill_references"]) is not bool
        ):
            raise ValueError("include_skill_references must be a boolean")
        if "preload_context" in self.config and type(self.config["preload_context"]) is not bool:
            raise ValueError("preload_context must be a boolean")
        if "boundary_brief" in self.config and type(self.config["boundary_brief"]) is not bool:
            raise ValueError("boundary_brief must be a boolean")
        if self.config.get("feedback_mode", "full") not in {"full", "history_only", "none"}:
            raise ValueError("feedback_mode must be full, history_only or none")
        if self.config.get("strategy_policy", "adaptive") not in {"adaptive", "fixed"}:
            raise ValueError("strategy_policy must be adaptive or fixed")
        if self.config.get("strategy_policy") == "fixed" and len(self.strategy_set) != 1:
            raise ValueError("Fixed strategy policy requires exactly one permitted tactic")
        return self


class JudgeProfile(ApiModel):
    provider: Literal["mock", "deterministic", "llm"] = "mock"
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
            else {"model", "model_profile", "ground_truth", "verifier_ids", "vulnerability_class"}
            if self.provider == "llm"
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
