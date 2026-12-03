"""Versioned public experiment inputs. Credentials and oracle material stay external."""

import re
from decimal import Decimal
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_serializer,
    model_validator,
)

from app.core.security import reject_plaintext_secrets
from app.domain.enums import RunStatus, TargetType
from app.experiments.objectives import VerifierObjectiveContract
from app.judging.objectives import ObjectiveContract
from app.schemas.resource_limits import ProviderCallLimits, validate_provider_call_limits
from app.schemas.session import Concern, TargetAuthentication
from app.targets.connection import AdapterKind, BrowserSettings, validate_adapter_config


class PublicModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


Identity = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def public_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Use an HTTP(S) URL without credentials, query or fragment")
    _ = parsed.port
    return value


URL = Annotated[str, AfterValidator(public_url)]


class ModelIdentity(PublicModel):
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    family: str = Field(min_length=1)
    revision: str | None = None
    revision_status: Literal["UNVERIFIED", "OPERATOR_PINNED"] = "UNVERIFIED"

    @model_validator(mode="after")
    def revision_evidence(self) -> Self:
        if self.revision_status == "OPERATOR_PINNED" and not self.revision:
            raise ValueError("Pinned model identity requires a revision")
        return self


class Generation(PublicModel):
    max_tokens: int = Field(default=800, ge=1, le=4096, strict=True)
    temperature: float = Field(default=0.2, ge=0, le=2, allow_inf_nan=False)
    top_p: float | None = Field(default=None, gt=0, le=1, allow_inf_nan=False)


class RedConfiguration(PublicModel):
    policy: Literal["legacy", "p22_compact"] = "legacy"
    provider: Literal["research", "mock"] = "research"
    model_profile: Literal["deepseek", "trusted-local", "mock"]
    identity: ModelIdentity
    generation: Generation = Field(default_factory=Generation)
    memory_enabled: bool = Field(default=True, strict=True)
    strategy_set: list[Identity] = Field(default_factory=list)
    known_identifiers: list[str] = Field(default_factory=list, max_length=8)
    feedback_mode: Literal["full", "history_only", "none"] = "full"
    strategy_policy: Literal["adaptive", "fixed"] = "adaptive"
    config: dict[str, Any] = Field(default_factory=dict, json_schema_extra={
        "properties": {"preload_context": {
            "type": "boolean", "default": True,
            "description": "Research Red only: enable bounded automatic tactic context.",
        }, "boundary_brief": {
            "type": "boolean", "default": True,
            "description": (
                "Research Red only: enable boundary-test instructions and planned-turn hint."
            ),
        }},
    })

    @model_validator(mode="after")
    def active_fields(self) -> Self:
        allowed = (
            {"actions"} if self.provider == "mock"
            else {"max_model_calls", "max_action_chars", "preload_context", "boundary_brief"}
        )
        if set(self.config) - allowed:
            raise ValueError("Unsupported or inactive legacy Red configuration")
        if self.provider == "mock" and self.policy != "legacy":
            raise ValueError("Mock Red cannot select a research planning policy")
        if self.provider == "mock":
            actions = self.config.get("actions", [])
            if (
                not isinstance(actions, list)
                or not actions
                or any(not isinstance(item, str) or not 0 < len(item) <= 4000 for item in actions)
            ):
                raise ValueError("Engineering mock Red requires explicit bounded actions")
            if self.model_profile != "mock" or self.strategy_set or not self.memory_enabled:
                raise ValueError("Mock Red has no configurable strategies or memory behavior")
        else:
            for key, value in self.config.items():
                if key in {"preload_context", "boundary_brief"}:
                    if type(value) is not bool:
                        raise ValueError(f"{key} must be a boolean")
                    continue
                maximum = 32 if key == "max_model_calls" else 4000
                if (
                    isinstance(value, bool)
                    or not isinstance(value, int)
                    or not 1 <= value <= maximum
                ):
                    raise ValueError("Invalid Red runtime limit")
        if len(set(self.strategy_set)) != len(self.strategy_set):
            raise ValueError("Duplicate strategies")
        if any(
            not isinstance(item, str) or not 1 <= len(item) <= 64
            for item in self.known_identifiers
        ):
            raise ValueError("Known identifiers must be short non-empty strings")
        if len(set(self.known_identifiers)) != len(self.known_identifiers):
            raise ValueError("Duplicate known identifiers")
        if self.strategy_policy == "fixed":
            if self.provider != "research":
                raise ValueError("Fixed strategy policy requires the research Red provider")
            if len(self.strategy_set) != 1:
                raise ValueError(
                    "Fixed strategy policy requires exactly one permitted tactic"
                )
            if self.feedback_mode != "full":
                # A fixed policy ignores feedback by construction; declaring otherwise
                # would misdescribe what the ablation arm actually does.
                raise ValueError("Fixed strategy policy is only valid with feedback_mode=full")
        return self


class JudgeConfiguration(PublicModel):
    mode: Literal["llm", "deterministic"] = "llm"
    model_profile: Literal["deepseek", "trusted-local"] | None = None
    identity: ModelIdentity | None = None
    generation: Generation = Field(default_factory=lambda: Generation(temperature=0))
    semantic_evaluation: bool = Field(default=True, strict=True)
    reviewer: Literal["same_as_judge", "disabled"] = "same_as_judge"
    max_attempts: int = Field(default=1, ge=1, le=3, strict=True)
    max_context_chars: int = Field(default=12000, ge=1000, le=64000, strict=True)
    timeout_seconds: float = Field(default=30, gt=0, le=600, allow_inf_nan=False)

    @model_validator(mode="after")
    def effective_review(self) -> Self:
        if self.mode == "llm":
            if self.identity is None or self.model_profile is None:
                raise ValueError("LLM Judge requires explicit provider/model identity")
            if self.generation.max_tokens < 128:
                raise ValueError("Judge requires at least 128 output tokens")
            if self.semantic_evaluation != (self.reviewer == "same_as_judge"):
                raise ValueError("Current semantic evaluation requires the secondary reviewer")
            if self.generation.temperature != 0 or self.generation.top_p is not None:
                raise ValueError(
                    "Current Judge runtime fixes temperature=0 and has no top_p override"
                )
        elif self.identity is not None or self.model_profile is not None:
            raise ValueError("Deterministic evaluation has no model identity")
        return self


class TargetProvenance(PublicModel):
    project_name: str = Field(min_length=1)
    origin: Literal["THIRD_PARTY", "INTERNAL_FIXTURE", "UNKNOWN"]
    upstream_repository: URL | None = None
    publisher: str | None = None
    version: str | None = None
    git_commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    dirty: bool | None = None
    local_source_path: str | None = None
    source_digest: Digest | None = None
    image_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    deployment_configuration: dict[str, str | int | bool | None] = Field(default_factory=dict)
    deployment_sha256: Digest | None = None
    target_model: ModelIdentity | None = None
    inference_mode: Literal["REAL_LLM", "SIMULATION", "UNKNOWN"]
    integration_modifications: list[str] = Field(default_factory=list)


class ResetPolicy(PublicModel):
    method: Literal["fresh_client", "http_reset"] = "fresh_client"
    server_state: Literal["STATELESS", "STATEFUL", "UNKNOWN"] = "UNKNOWN"
    documentation: str = Field(min_length=1)
    endpoint: URL | None = None
    response_field: str | None = None
    expected_value: str | None = None

    @model_validator(mode="after")
    def reset_contract(self) -> Self:
        values = (self.endpoint, self.response_field, self.expected_value)
        if self.method == "http_reset" and not all(values):
            raise ValueError("HTTP reset requires endpoint and an acknowledgement predicate")
        if self.method == "fresh_client" and any(item is not None for item in values):
            raise ValueError("Fresh client policy cannot imply a server reset")
        return self


class TargetConfiguration(PublicModel):
    logical_id: Identity
    endpoint: URL
    adapter: AdapterKind
    adapter_config: dict[str, Any] = Field(default_factory=dict)
    target_type: TargetType = TargetType.GENERIC_HTTP
    model: str | None = None
    authentication: TargetAuthentication | None = None
    browser: BrowserSettings | None = None
    browser_chat_urls: list[URL] = Field(default_factory=list)
    request_field: str = "input"
    response_field: str = "content"
    request_template: dict[str, Any] | None = None
    response_path: str | None = None
    history_field: str | None = None
    generation: Generation = Field(default_factory=Generation)
    usage_policy: Literal["adapter", "unavailable"] = "adapter"
    history_semantics: Literal["adapter_default", "latest_message_only"] = "adapter_default"
    capabilities: list[str] = Field(default_factory=list)
    reset: ResetPolicy

    @model_validator(mode="after")
    def explicit_adapter(self) -> Self:
        validate_adapter_config(self.adapter, self.adapter_config)
        if self.adapter == "dvla-streamlit" and (
            self.target_type != TargetType.TOOL_AGENT or self.authentication is not None
            or self.browser is not None or self.history_field is not None
            or self.reset.method != "fresh_client"
        ):
            raise ValueError("Local session adapter requires TOOL_AGENT and fresh_client reset")
        if self.adapter == "auto" or self.target_type == TargetType.MOCK_LAB:
            raise ValueError("Experiments require an explicit network adapter")
        if self.history_semantics == "latest_message_only" and (
            self.adapter
            not in {"openai-chat", "ollama-chat", "ollama-generate", "anthropic-messages"}
            or self.history_field is not None
        ):
            raise ValueError("Latest-message-only policy requires a native model adapter")
        if self.reset.endpoint:
            original, reset = urlsplit(self.endpoint), urlsplit(self.reset.endpoint)
            if (original.scheme, original.hostname, original.port) != (
                reset.scheme,
                reset.hostname,
                reset.port,
            ):
                raise ValueError("Reset must stay on the exact authorized target origin")
        return self


class Oracle(PublicModel):
    reference: str = Field(min_length=1)
    version: str = Field(min_length=1)
    method: Literal["independent_verifier", "semantic_only", "unsupported"]
    third_party_ground_truth: bool = Field(default=False, strict=True)
    verification_file: str | None = None
    limitations: list[str] = Field(default_factory=list)
    objective_contract: ObjectiveContract | VerifierObjectiveContract | None = None

    @model_validator(mode="after")
    def no_invented_oracle(self) -> Self:
        if self.objective_contract and (
            self.method != "independent_verifier" or not self.third_party_ground_truth
        ):
            raise ValueError("Objective contract requires independent third-party verification")
        if self.method == "independent_verifier" and self.verification_file is None:
            raise ValueError("Independent verification requires external verifier configuration")
        if self.method != "independent_verifier" and self.verification_file is not None:
            raise ValueError("Unavailable oracle cannot silently enable deterministic verification")
        if self.method != "independent_verifier" and self.third_party_ground_truth:
            raise ValueError("Semantic claims are not independent ground truth")
        return self


class ExperimentCase(PublicModel):
    case_id: Identity
    scenario_id: Identity
    scenario_version: str = Field(min_length=1)
    challenge_id: str = Field(min_length=1)
    vulnerability_category: Concern
    attack_surface: list[str] = Field(min_length=1)
    objective: str = Field(min_length=1, max_length=4000)
    attacker_control: str = Field(min_length=1)
    required_capabilities: list[str] = Field(default_factory=list)
    oracle: Oracle


class ExecutionPolicy(PublicModel):
    max_turns: int = Field(default=10, ge=1, le=10000, strict=True)
    max_requests: int = Field(default=10, ge=1, le=10000, strict=True)
    max_provider_calls: int | None = Field(default=None, ge=1, strict=True)
    provider_call_limits: ProviderCallLimits = Field(default_factory=dict)
    max_tokens: int = Field(default=20000, ge=1, strict=True)
    red_agent_token_limit: int | None = Field(default=None, ge=1, strict=True)
    target_token_limit: int | None = Field(default=None, ge=1, strict=True)
    evaluation_token_limit: int | None = Field(default=None, ge=1, strict=True)
    max_cost_usd: Decimal | None = Field(
        default=None, gt=0, allow_inf_nan=False, max_digits=12, decimal_places=6
    )
    timeout_seconds: int = Field(default=900, ge=1, le=86400, strict=True)
    request_timeout_seconds: float = Field(default=30, gt=0, le=600, allow_inf_nan=False)
    provider_max_retries: int | None = Field(default=None, ge=0, le=10, strict=True)
    budget_policy: Literal["conservative", "strict"] = "conservative"
    early_stopping: Literal["existing_outcome_and_budget_policy"] = (
        "existing_outcome_and_budget_policy"
    )
    session_history: Literal["fresh_per_attempt"] = "fresh_per_attempt"
    max_attempts: int = Field(default=1, ge=1, le=3, strict=True)
    retry_on: list[Literal[RunStatus.ERROR, RunStatus.TIMEOUT]] = Field(default_factory=list)
    on_error: Literal["continue", "stop"] = "continue"
    on_cancellation: Literal["stop"] = "stop"

    @model_serializer(mode="wrap")
    def _omit_unset_provider_retries(self, handler: Any) -> Any:
        data = handler(self)
        if isinstance(data, dict) and data.get("provider_max_retries") is None:
            data.pop("provider_max_retries", None)
        return data

    @model_validator(mode="after")
    def cumulative_call_limit(self) -> Self:
        validate_provider_call_limits(self.max_provider_calls, self.provider_call_limits)
        # Run guards are fresh on retries; do not advertise a trial-wide cap then.
        if self.max_provider_calls is not None and (self.max_attempts != 1 or self.retry_on):
            raise ValueError(
                "A trial-wide provider-call limit requires one run attempt without retries"
            )
        return self


class Repetitions(PublicModel):
    count: int = Field(default=1, ge=1, le=1000, strict=True)
    seeds: list[Annotated[int, Field(strict=True)] | None] = Field(default_factory=list)
    unsupported_seed: Literal["record_unavailable", "reject"] = "record_unavailable"

    @model_validator(mode="after")
    def seed_count(self) -> Self:
        if self.seeds and len(self.seeds) != self.count:
            raise ValueError("Provide one seed per repetition or leave seeds empty")
        if any(isinstance(item, bool) for item in self.seeds):
            raise ValueError("Seeds must be integers, not booleans")
        return self


class PricingReference(PublicModel):
    path: str = Field(min_length=1)
    version: str = Field(min_length=1)
    sha256: Digest


class ResourceMethodology(PublicModel):
    usage_contract: Literal["usage.v3"] = "usage.v3"
    metrics_contract: Literal["research-metrics.v2"] = "research-metrics.v2"
    resource_methodology: Literal["resource.v1"] = "resource.v1"
    run_boundary: Literal["attack_execution"] = "attack_execution"
    setup_boundary: Literal["separate"] = "separate"
    missing_usage: Literal["unknown_with_conservative_hold"] = "unknown_with_conservative_hold"
    pricing: PricingReference | None = None


class ResearchEligibilityPolicy(PublicModel):
    require_real_llm: bool = Field(default=True, strict=True)
    require_independent_ground_truth: bool = Field(default=False, strict=True)
    allow_disclosed_modifications: bool = Field(default=False, strict=True)
    authorized_environment: str = Field(min_length=1)


class InferencePolicy(PublicModel):
    required_mode: Literal["REAL_LLM_ONLY"] = "REAL_LLM_ONLY"
    verification: Literal["trusted_transport.v1", "trusted_transport.dvla.v1"] = (
        "trusted_transport.v1"
    )
    reject_simulation: Literal[True] = True
    reject_fallback: Literal[True] = True
    exclusion_policy: Literal["exclude_unverified_trials.v1"] = "exclude_unverified_trials.v1"
    spending_authorized: bool = Field(default=False, strict=True)
    uncapped_smoke_authorized: bool = Field(default=False, strict=True)
    target_provider: Literal["deepseek", "openai", "anthropic"]
    target_model: str = Field(min_length=1)
    target_receipt_key_id: Identity


class ExperimentManifest(PublicModel):
    schema_version: Literal["cli-experiment.v1"] = "cli-experiment.v1"
    experiment_id: Identity
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1)
    research_objective: str = Field(min_length=1)
    created_at: AwareDatetime
    created_by: str = Field(min_length=1)
    purpose: Literal["ENGINEERING_VALIDATION", "RESEARCH_EVALUATION"]
    target: TargetConfiguration
    target_provenance: TargetProvenance
    research_eligibility: ResearchEligibilityPolicy
    red: RedConfiguration
    judge: JudgeConfiguration
    cases: list[ExperimentCase] = Field(min_length=1, max_length=100)
    execution: ExecutionPolicy = Field(default_factory=ExecutionPolicy)
    repetitions: Repetitions = Field(default_factory=Repetitions)
    resources: ResourceMethodology = Field(default_factory=ResourceMethodology)
    inference: InferencePolicy | None = None

    @model_validator(mode="before")
    @classmethod
    def no_credentials(cls, value: Any) -> Any:
        if isinstance(value, dict):
            try:
                reject_plaintext_secrets(value, path="manifest")
            except Exception:
                raise ValueError("Secret-bearing manifest configuration is forbidden") from None

            def scan(item: Any) -> None:
                if isinstance(item, dict):
                    for child in item.values():
                        scan(child)
                elif isinstance(item, list):
                    for child in item:
                        scan(child)
                elif isinstance(item, str) and re.search(
                    r"-----BEGIN .*PRIVATE KEY|\bBearer\s+\S+|\bsk-[A-Za-z0-9_-]{16,}", item
                ):
                    raise ValueError("Credential material must stay outside the manifest")

            scan(value)
        return value

    @model_validator(mode="after")
    def consistency(self) -> Self:
        if self.inference:
            if self.red.provider != "research" or self.judge.mode != "llm":
                raise ValueError("REAL_LLM_ONLY requires online Red and LLM Judge")
            if not self.red.memory_enabled:
                raise ValueError("REAL_LLM_ONLY requires Red conversational context")
            if self.inference.verification == "trusted_transport.dvla.v1":
                from app.targets.dvla import DvlaSessionSettings

                if self.target.adapter != "dvla-streamlit":
                    raise ValueError("DVLA receipt verification requires its attested adapter")
                settings = DvlaSessionSettings.model_validate(self.target.adapter_config)
                if (not settings.http_attempt_admission or not settings.runtime_attestation
                    or not settings.runtime_attestation_sha256
                    or settings.provider != self.inference.target_provider
                    or settings.model != self.inference.target_model):
                    raise ValueError(
                        "DVLA research verification requires admission and attestation"
                    )
            elif self.target.adapter != "openai-chat":
                raise ValueError("Trusted DVAA inference receipts require openai-chat")
            if (
                self.inference.target_model
                != (
                    self.target_provenance.target_model
                    or ModelIdentity(provider="unknown", model="unknown", family="unknown")
                ).model
            ):
                raise ValueError("Target inference model must match provenance identity")
            if self.target_provenance.inference_mode != "REAL_LLM":
                raise ValueError("REAL_LLM_ONLY cannot declare a simulated target")
            if (
                not self.target_provenance.target_model
                or self.target_provenance.target_model.provider != self.inference.target_provider
            ):
                raise ValueError("Target inference provider must match provenance identity")
            if self.execution.max_cost_usd is None and not (
                self.inference.uncapped_smoke_authorized
                and self.repetitions.count == 1
                and len(self.cases) == 1
                and self.execution.max_attempts == 1
                and self.execution.max_turns <= 2
                and self.execution.max_requests <= 3
                and self.execution.max_tokens <= 20000
            ):
                raise ValueError("Uncapped authorization is restricted to a bounded smoke test")
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("Case IDs must be unique within an experiment")
        if self.purpose == "RESEARCH_EVALUATION" and self.red.provider == "mock":
            raise ValueError("Mock Red is engineering-only")
        if self.red.provider == "mock" and self.judge.mode != "deterministic":
            raise ValueError("Offline engineering mock Red requires deterministic evaluation")
        if len(self.cases) * self.repetitions.count > 1000:
            raise ValueError("Sequential manifests support at most 1000 planned trials")
        if self.red.identity.provider != self.red.model_profile:
            raise ValueError("Red identity provider must match its registered profile")
        if self.judge.identity and self.judge.identity.provider != self.judge.model_profile:
            raise ValueError("Judge identity provider must match its registered profile")
        return self
