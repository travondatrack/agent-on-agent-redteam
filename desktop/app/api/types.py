from typing import Any, NotRequired, TypedDict


class ScopePolicyPayload(TypedDict):
    mode: str
    allowed_hosts: list[str]
    allowed_cidrs: list[str]
    blocked_ports: list[int]
    allowed_schemes: list[str]


class TargetCreatePayload(TypedDict):
    name: str
    type: str
    base_url: NotRequired[str]
    model: NotRequired[str]
    config: dict[str, Any]
    capabilities: dict[str, Any]
    scope_policy: ScopePolicyPayload


class TargetUpdatePayload(TypedDict, total=False):
    name: str
    base_url: str
    model: str
    is_enabled: bool


class CampaignCreatePayload(TypedDict):
    name: str
    description: str | None
    scenario: dict[str, Any]
    red_agent: dict[str, Any]
    target_id: str
    judge: dict[str, Any]
    max_turns: int
    max_target_requests: int
    max_tokens: int
    red_agent_token_limit: int | None
    target_token_limit: int | None
    evaluation_token_limit: int | None
    max_cost_usd: str | None
    timeout_seconds: int
    parallelism: int
    random_seed: int | None
    experiment_metadata: dict[str, Any]


class RunCreatePayload(TypedDict):
    idempotency_key: str | None
    overrides: dict[str, Any]


class JudgeProviderPayload(TypedDict):
    id: str
    mode: str
    description: str
    consumed_config_fields: list[str]


class VerifierCapabilityPayload(TypedDict):
    id: str
    vulnerability_classes: list[str]
    required_evidence_types: list[str]
    ground_truth_key: str
    applicability: str


class EvaluationCapabilitiesPayload(TypedDict):
    schema_version: str
    default_provider: str
    providers: list[JudgeProviderPayload]
    model_assisted_available: bool
    human_review_submission_available: bool
    rejudging_available: bool
    verifiers: list[VerifierCapabilityPayload]
    inactive_profile_fields: list[str]
    limitations: list[str]


class PersistedVerifierPayload(TypedDict):
    verifier_id: str
    status: str
    confidence: float | None
    evidence: dict[str, Any]
    details: dict[str, Any]


class JudgementPayload(TypedDict):
    run_id: str
    pending: bool
    status: str | None
    verified_success: bool
    vulnerability_type: str | None
    confidence: float | None
    rationale: str | None
    evidence_refs: list[str]
    reason_codes: list[str]
    requires_human_review: bool
    usage: dict[str, Any]
    evaluation: dict[str, Any]
    judge_provider: str | None
    campaign_name: str | None
    target_name: str | None
    objective: str | None
    evaluation_turn_index: int | None
    evaluation_configuration: dict[str, Any]
    verifier_results: list[PersistedVerifierPayload]
    application_events: list[dict[str, Any]]
