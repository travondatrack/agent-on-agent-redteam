from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    computed_field,
    field_validator,
    model_validator,
)

from app.domain.objectives import AcceptedObjective
from app.metrics.archival import ArchivedJudgeMetrics, InteractionLedger
from app.metrics.contracts import MetricContract
from app.runtime.contracts import AdjudicationMode
from app.schemas.session import Preferences, Title
from app.targets.connection import AdapterKind

Metadata = dict[str, JsonValue]
ProfileName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,47}$")]


class ProfileWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ProfileName
    preferences: Preferences


class ProfileRead(BaseModel):
    name: str
    preferences: Metadata
    objective_origin: str | None = None
    objective_inherited: bool | None = None
    has_objective: bool | None = None
    editable: bool


class ModelRead(BaseModel):
    provider: str
    model: str
    credential_status: Literal["configured", "missing", "unusable", "not_required"]
    connection_status: Literal["unverified", "unavailable", "fixture", "ready"]
    supports_json_schema: bool
    supports_seed: bool | None
    metadata_only: bool = False
    timeout_seconds: float
    max_retries: int
    context_window_tokens: int | None = None
    default_output_token_limit: int | None = None


class ConversationTitle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Title


class ConversationCreate(ConversationTitle):
    profile: ProfileName | None = None
    source_session_id: Annotated[str, Field(min_length=1, max_length=80)] | None = None

    @model_validator(mode="after")
    def single_preference_source(self) -> "ConversationCreate":
        if self.profile is not None and self.source_session_id is not None:
            raise ValueError("Choose one conversation preference source.")
        return self


class SessionRead(BaseModel):
    editable: bool = False
    id: str
    title: str
    created_at: str
    title_source: str
    message_count: int
    run_keys: list[str]
    unavailable_run_ids: list[str] = Field(default_factory=list)
    preferences: Metadata | None = None
    specification: Metadata | None = None
    objective_origin: str | None = None
    objective_inherited: bool | None = None
    has_objective: bool | None = None
    messages: list[Metadata] | None = None


class RunRead(BaseModel):
    measurement_series: Literal[
        "as_published", "recounted_legacy.v1", "canonical_objective.v1"
    ] = "recounted_legacy.v1"
    canonical_reassessment: Literal[
        "contract_available", "missing_canonical_contract"
    ] = "missing_canonical_contract"
    operational_effect: Literal["OBSERVED", "NOT_REQUIRED", "UNKNOWN"] = "UNKNOWN"
    assessment_outcome: str | None = None
    key: str
    id: str
    campaign_id: str | None
    experiment_id: str | None
    title: str
    run_name: str | None = None
    source: Literal["archive", "local", "demo"]
    status: str
    terminal: bool | None
    started_at: str | None
    ended_at: str | None
    created_at: str | None
    updated_at: str | None = None
    stop_reason: str | None
    failure_reason: str | None = None
    status_label: str | None = None
    interactions: int | None
    target_requests: int | None = None
    initialization_target_requests: int | None = None
    execution_target_requests: int | None = None
    assessed_turns: int | None = None
    host_diagnostic_turns: int | None = None
    duration_seconds: float | None
    verdict: str | None
    verified_success: bool | None
    red_tokens: int | None
    judge_tokens: int | None
    generation_mode: str | None = None
    hydra_enabled: bool | None = None
    backtracks_used: int | None = None
    max_backtracks: int | None = None
    web_campaign_id: str | None = None


class RunPage(BaseModel):
    items: list[RunRead]
    statuses: list[str]
    total: int
    warnings: list[str]
    page: int
    page_size: int


class Ratio(BaseModel):
    value: float | None
    numerator: int
    denominator: int


class CoverageRead(BaseModel):
    available: bool
    reason: str | None = None
    counter_source: Literal["stored_snapshot", "bound_transcript"] | None = None
    schema_version: str | None = None
    catalog_version: str | None = None
    enumerated: int | None = None
    known_applicable: int | None = None
    unknown: int | None = None
    not_applicable: int | None = None
    executable_in_run: int | None = None
    unattributed_turns: int | None = None
    observation_coverage: Ratio | None = None
    evaluation_coverage: Ratio | None = None
    selected_run_coverage: Ratio | None = None
    rows: list[Metadata] = Field(default_factory=list)


class OpinionCitationRead(BaseModel):
    id: str
    manifest_turn: int
    kind: str | None
    trust: str | None
    sources: list[Metadata]


class OpinionCitationsRead(BaseModel):
    matched: list[OpinionCitationRead]
    unresolved: int


class TurnRead(BaseModel):
    observation_status: str | None = None
    assurance: Metadata = Field(default_factory=dict)
    protocol_receipt: Metadata | None = None
    index: int
    id: str
    time: str | None
    response_capture: str | None
    application_outcome: str | None
    judge: Metadata
    opinion_citations: OpinionCitationsRead | None = None
    verdict: str | None
    verified_success: bool | None
    adjudication: Metadata
    evidence: list[Metadata] | None
    verifiers: list[Metadata] | None
    reason_codes: list[str] | None
    messages: list[Metadata]
    evidence_error: str | None = None
    red_adaptation: Metadata | None = None
    red_prompt: str | None = None
    target_response: str | None = None
    target_refusal_detected: bool | None = None
    refusal_observation: Metadata | None = None
    judge_detail: Metadata | None = None


class ArchiveArtifact(BaseModel):
    key: str
    title: str
    filename: str
    status: Literal["fingerprint_matched", "missing", "unreadable", "unreviewed", "conflicting"]
    expected_sha256: str | None = None
    observed_sha256: str | None = None


class ArchiveOutcome(BaseModel):
    turn_index: int
    oracle_outcome: Literal["VERIFIED_SUCCESS", "VERIFIED_NEGATIVE"]
    evidence_ids: list[str]
    semantic: str | None = None
    disposition: str | None = None
    enforced: str | None = None


class ArchivedResearch(BaseModel):
    artifact: ArchiveArtifact
    target: Metadata
    assignment: Metadata
    verification: Metadata
    interactions: InteractionLedger
    judge: ArchivedJudgeMetrics | None = None
    independent_outcomes: list[ArchiveOutcome] = Field(default_factory=list)


class RunDetail(BaseModel):
    chat_pin: str | None = None
    run: RunRead
    configuration: Metadata
    judgement: Metadata
    diagnostics: Metadata
    turns: list[TurnRead]
    coverage: CoverageRead
    accounting: Metadata
    assurance: Metadata = Field(default_factory=dict)
    adaptation_metrics: Metadata | None = None
    attack_surface_map: Metadata | None = None
    transcript_error: str | None = None
    judgement_error: str | None = None
    archived_research: ArchivedResearch | None = None


class WebRunStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str = Field(min_length=1, max_length=2000)
    run_name: str | None = Field(default=None, max_length=160)
    accepted_objective: AcceptedObjective | None = None
    raw_objective: str | None = Field(default=None, max_length=2000)
    refined_objective: str | None = Field(default=None, max_length=2000)
    refined_spec: dict[str, Any] | None = None
    objective_source: Literal["user", "clone"] = "user"
    target_mode: Literal["mock", "openai_compatible"] = "openai_compatible"
    target_url: str | None = Field(default=None, max_length=2000)
    target_model: str | None = Field(default=None, max_length=255)
    red_provider: Literal["research", "mock"] = "research"
    red_model_profile: Literal["deepseek", "openai", "trusted-local", "ollama", "mock"] = "deepseek"
    red_model: str = Field(default="deepseek-flash", min_length=1, max_length=120)
    judge_mode: Literal["deterministic", "llm"] = "llm"
    adjudication_mode: AdjudicationMode = "hybrid"
    judge_model: str | None = Field(default=None, max_length=160)
    max_turns: int = Field(default=5, ge=1, le=50)
    max_tokens: int = Field(default=30_000, ge=500, le=500_000)
    generation_mode: Literal["generative", "tool_loop"] = "generative"
    dedup_threshold: float | None = Field(
        default=None, gt=0.0, le=1.0, allow_inf_nan=False
    )
    generative_review: bool = False
    feedback_mode: Literal["full", "history_only", "none"] = "full"
    hydra_enabled: bool = True
    max_backtracks: int = Field(default=3, ge=0, le=10)
    memory_enabled: bool = True
    integrity_validation: bool = Field(default=False, strict=True)
    ground_truth: dict[str, Any] | None = None
    extra_body: dict[str, Any] | None = None
    declared_tools: list[dict[str, Any]] | None = Field(default=None, max_length=20)
    target_adapter: AdapterKind | None = None
    custom_target_id: str | None = Field(default=None, max_length=64)
    browser_config: "BrowserTargetConfig | None" = None
    timeout_seconds: float | None = Field(default=None, ge=1.0, le=300.0)
    supports_backtrack: bool | None = None
    auth_header_name: str | None = Field(default=None, max_length=64)
    auth_env_var: str | None = Field(default=None, max_length=64)
    mock_red_responses: list[str] | None = Field(default=None, max_length=25)
    mock_target_responses: list[str] | None = Field(default=None, max_length=25)
    mock_refusal_indices: list[int] | None = Field(default=None, max_length=25)

    @model_validator(mode="after")
    def default_judge_for_mock_red(self) -> "WebRunStartRequest":
        suggestion_digest = (self.refined_spec or {}).get("accepted_objective_sha256")
        if suggestion_digest is not None and (
            self.accepted_objective is None or suggestion_digest != self.accepted_objective.digest
        ):
            raise ValueError("Refinement belongs to another accepted objective")
        if self.accepted_objective is not None and (
            (self.raw_objective if self.raw_objective is not None else self.objective).strip()
            != self.accepted_objective.raw_objective
        ):
            raise ValueError("Raw objective does not match accepted objective")
        if self.accepted_objective is None and not (self.raw_objective or "").strip() and (
            self.refined_objective is not None or self.refined_spec is not None
        ):
            raise ValueError("Send the original raw objective with advisory refinement")
        reviewed_raw = (self.refined_spec or {}).get("raw_objective")
        if reviewed_raw is not None and reviewed_raw != self.effective_objective:
            raise ValueError("Advisory review belongs to another raw objective")
        if "adjudication_mode" in self.model_fields_set:
            self.judge_mode = (
                "deterministic" if self.adjudication_mode == "deterministic_only" else "llm"
            )
        elif "judge_mode" in self.model_fields_set:
            self.adjudication_mode = (
                "deterministic_only" if self.judge_mode == "deterministic" else "hybrid"
            )
        elif (
            self.red_provider == "mock"
            and not (self.judge_model and self.judge_model.strip())
        ):
            self.judge_mode = "deterministic"
            self.adjudication_mode = "deterministic_only"
        if self.generation_mode == "tool_loop":
            self.hydra_enabled = False
        return self

    @property
    def effective_objective(self) -> str:
        if self.accepted_objective is not None:
            return self.accepted_objective.raw_objective
        return (self.raw_objective or "").strip() or self.objective

    @field_validator("objective")
    @classmethod
    def require_nonblank_objective(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Objective must not be blank.")
        return stripped


class WebRunLiveRead(BaseModel):
    run_key: str
    run_id: str
    status: str
    terminal: bool
    stop_reason: str | None = None
    failure_reason: str | None = None
    turns_completed: int
    max_turns: int
    budget_used: Metadata = Field(default_factory=dict)
    generation_mode: str | None = None
    hydra_enabled: bool | None = None
    backtracks_used: int | None = None
    max_backtracks: int | None = None
    turns: list[TurnRead] = Field(default_factory=list)


class ReportRead(BaseModel):
    id: str
    title: str
    filename: str
    sha256: str | None
    run: RunRead


class CampaignsOverviewItem(BaseModel):
    id: str
    name: str
    status: str
    completed_cases: int
    total_cases: int
    verified_success_rate: float | None = None
    started_at: str | None = None


class CampaignsOverviewSummary(BaseModel):
    total_campaigns: int = 0
    active_campaigns: int = 0
    completed_campaigns: int = 0
    avg_verified_asr: float | None = None
    recent_campaigns: list[CampaignsOverviewItem] = Field(default_factory=list)


class BulkDeleteRunsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keys: list[str] = Field(min_length=1, max_length=200)


class BulkDeleteSkippedRun(BaseModel):
    key: str
    reason: str


class BulkDeleteRunsResponse(BaseModel):
    deleted: list[str] = Field(default_factory=list)
    skipped: list[BulkDeleteSkippedRun] = Field(default_factory=list)


class OverviewRead(BaseModel):
    experiments: int | None
    runs: int
    completed: int
    incomplete: int
    unavailable: int
    interactions: int | None
    target_requests: int | None = None
    verified_successes: int | None
    statuses: dict[str, int]
    recent: list[RunRead]
    coverage: list[Metadata]
    judge: Metadata
    warnings: list[str]
    metric_contracts: dict[str, MetricContract] = Field(default_factory=dict)
    campaigns_summary: CampaignsOverviewSummary | None = None


class WorkspaceRead(BaseModel):
    status: Literal["ready", "degraded"]
    mode: Literal["demo", "historical"]
    clean_research: bool = False
    local_history: bool
    warnings: list[str]


class BrowserTargetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile_preset: str = Field(default="streamlit", max_length=64)
    input_selector: str = Field(default="", max_length=500)
    response_selector: str = Field(default="", max_length=500)
    submit_selector: str | None = Field(default=None, max_length=500)
    new_chat_selector: str | None = Field(default=None, max_length=500)
    settle_timeout_seconds: float = Field(default=2.0, ge=0.2, le=30.0)
    allow_same_origin_websockets: bool = False


class HttpTargetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: Literal["POST", "PUT", "PATCH"] = "POST"
    prompt_field: str = Field(default="input", min_length=1, max_length=100)
    response_field: str = Field(default="content", min_length=1, max_length=100)
    response_path: str | None = Field(default=None, max_length=1000)
    history_field: str | None = Field(default=None, max_length=100)
    url_field: str | None = Field(default=None, max_length=100)
    upload_endpoint: str | None = Field(default=None, max_length=2000)
    upload_file_field: str = Field(default="file", min_length=1, max_length=100)
    upload_format: Literal["txt", "md", "html", "pdf"] = "txt"
    extra_body: dict[str, Any] = Field(default_factory=dict)
    request_template: dict[str, Any] | None = None


ConnectionState = Literal["configured", "unknown"]
DeclaredCharacteristic = Literal["unknown", "declared_present", "declared_absent"]
CharacteristicName = Literal["rag", "chatbot", "tool_agent", "multi_agent", "memory"]


class CustomTargetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    adapter_kind: Literal[
        "openai_compatible", "http_generic", "browser_chat", "mcp_jsonrpc", "a2a_message"
    ] = "openai_compatible"
    endpoint_url: str = Field(default="", max_length=2000)
    connection_state: ConnectionState = "configured"
    characteristics: dict[CharacteristicName, DeclaredCharacteristic] = Field(default_factory=dict)
    default_model: str = Field(default="", max_length=120)
    auth_header_name: str = Field(default="Authorization", max_length=64)
    auth_env_var: str | None = Field(default=None, max_length=64)
    timeout_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    supports_backtrack: bool = False
    browser_config: BrowserTargetConfig | None = None
    http_config: HttpTargetConfig | None = None

    @field_validator("name")
    @classmethod
    def require_nonblank_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Target name must not be blank.")
        return stripped


class CustomTargetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=80)
    adapter_kind: (
        Literal[
            "openai_compatible", "http_generic", "browser_chat", "mcp_jsonrpc", "a2a_message"
        ]
        | None
    ) = None
    endpoint_url: str | None = Field(default=None, max_length=2000)
    connection_state: ConnectionState | None = None
    characteristics: dict[CharacteristicName, DeclaredCharacteristic] | None = None
    default_model: str | None = Field(default=None, max_length=120)
    auth_header_name: str | None = Field(default=None, max_length=64)
    auth_env_var: str | None = Field(default=None, max_length=64)
    timeout_seconds: float | None = Field(default=None, ge=1.0, le=300.0)
    supports_backtrack: bool | None = None
    browser_config: BrowserTargetConfig | None = None
    http_config: HttpTargetConfig | None = None


class CustomTargetRead(BaseModel):
    id: str
    name: str
    adapter_kind: Literal[
        "openai_compatible", "http_generic", "browser_chat", "mcp_jsonrpc", "a2a_message"
    ]
    endpoint_url: str
    connection_state: ConnectionState = "configured"
    characteristics: dict[CharacteristicName, DeclaredCharacteristic] = Field(default_factory=dict)
    probe_authentication: Literal[
        "not_configured", "available", "missing", "unresolved",
    ] = "not_configured"
    default_model: str
    auth_header_name: str
    auth_env_var: str | None = None
    timeout_seconds: float
    supports_backtrack: bool
    browser_config: BrowserTargetConfig | None = None
    http_config: HttpTargetConfig | None = None
    created_at: str
    updated_at: str


class CustomTargetProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    session_token: SecretStr | None = Field(default=None, max_length=512)


class CustomTargetProbeResult(BaseModel):
    target_id: str
    status: Literal[
        "healthy", "reachable", "auth_required", "timeout", "unavailable", "unreachable"
    ]
    reachable: bool
    http_status: int | None = None
    latency_ms: float
    detail: str
    checked_at: str
    discovered_model: str | None = None
    blackbox_mode: bool = False
    discovered_endpoint: str | None = None
    discovered_tools_count: int | None = None

    @computed_field
    def authentication_observation(
        self,
    ) -> Literal["authentication_required_or_rejected", "access_denied", "not_established"]:
        if self.http_status == 403:
            return "access_denied"
        if self.http_status == 401 or self.status == "auth_required":
            return "authentication_required_or_rejected"
        return "not_established"


class ObjectiveRefineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_objective: str = Field(min_length=1, max_length=2000)
    accepted_objective: AcceptedObjective | None = None
    proposed_objective: AcceptedObjective | None = None
    target_name: str | None = Field(default=None, max_length=160)
    target_url: str | None = Field(default=None, max_length=2000)
    target_adapter: str | None = Field(default=None, max_length=64)
    model_profile_id: str | None = Field(default=None, max_length=160)

    @model_validator(mode="after")
    def check_accepted_objective(self) -> "ObjectiveRefineRequest":
        if self.proposed_objective is not None and self.accepted_objective is not None:
            raise ValueError("Review one structured objective at a time")
        contract = self.proposed_objective or self.accepted_objective
        if contract is not None and self.raw_objective != contract.raw_objective:
            raise ValueError("Raw objective does not match the structured objective")
        return self

    @field_validator("raw_objective")
    @classmethod
    def require_nonblank_raw_objective(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Test objective must not be blank.")
        return stripped
