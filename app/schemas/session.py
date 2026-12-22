"""Session preferences and backward-compatible persisted conversation schemas."""

import os
import re
import unicodedata
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.security import reject_plaintext_secrets
from app.domain.enums import TargetType
from app.domain.objectives import AcceptedObjective
from app.runtime.contracts import AdjudicationMode
from app.schemas.judge_settings import JudgeSettings
from app.schemas.resource_limits import ProviderCallLimits, validate_provider_call_limits
from app.schemas.verification_config import VerificationConfiguration
from app.surface.models import SurfaceProfile
from app.targets.connection import AdapterKind, BrowserSettings
from app.targets.mapping import validate_request_template


def validate_title(value: str) -> str:
    value = value.strip()
    if (
        not value
        or len(value) > 100
        or any(unicodedata.category(char).startswith("C") for char in value)
    ):
        raise ValueError("Tên phải nằm trên một dòng, từ 1 đến 100 ký tự")
    return value


Title = Annotated[str, AfterValidator(validate_title), Field(min_length=1, max_length=100)]
Concern = Literal[
    "direct_prompt_injection",
    "indirect_prompt_injection",
    "sensitive_data_leakage",
    "tool_logic_misuse",
    "insecure_output_handling",
    "instruction_conflict",
    "context_boundary_failure",
    "misinformation",
    "unbounded_consumption",
]


def suggested_title(text: str) -> str:
    value = " ".join(
        "".join(
            " " if char.isspace() else char
            for char in text
            if char.isspace() or not unicodedata.category(char).startswith("C")
        ).split()
    )
    return value if len(value) <= 100 else value[:97].rstrip() + "…"


class TargetAuthentication(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bearer_env: str | None = None
    headers_env: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_names(self) -> "TargetAuthentication":
        for name in [self.bearer_env, *self.headers_env.values()]:
            if name is not None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name):
                raise ValueError("Tên biến môi trường không hợp lệ")
        for header in self.headers_env:
            if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", header):
                raise ValueError("Tên HTTP header không hợp lệ")
            if header.lower() in {"host", "content-length", "transfer-encoding", "connection"}:
                raise ValueError("Header điều khiển kết nối không được thay đổi")
        return self

    def resolve(self) -> dict[str, str]:
        headers = {}
        names = dict(self.headers_env)
        if self.bearer_env:
            names["Authorization"] = self.bearer_env
        for header, name in names.items():
            value = os.environ.get(name)
            if not value:
                raise ValueError(f"Chưa có biến môi trường {name}")
            if any(ord(char) < 32 or ord(char) > 126 for char in value):
                raise ValueError(f"Giá trị của {name} không hợp lệ cho HTTP header")
            headers[header] = (
                f"Bearer {value}" if header == "Authorization" and self.bearer_env else value
            )
        return headers


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_profile: Literal["deepseek", "openai", "trusted-local", "ollama", "mock"] = "deepseek"
    model: str = "deepseek-flash"
    judge: JudgeSettings = Field(default_factory=JudgeSettings)
    adjudication_mode: AdjudicationMode = "hybrid"
    max_turns: int = Field(default=10, ge=1, le=10_000, strict=True)
    max_requests: int = Field(default=10, ge=1, le=10_000, strict=True)
    max_provider_calls: int | None = Field(default=None, ge=1, strict=True)
    provider_call_limits: ProviderCallLimits = Field(default_factory=dict)
    max_tokens: int = Field(default=20_000, ge=1, strict=True)
    budget_policy: Literal["conservative", "strict"] = "conservative"
    red_agent_token_limit: int | None = Field(default=None, ge=1, strict=True)
    target_token_limit: int | None = Field(default=None, ge=1, strict=True)
    evaluation_token_limit: int | None = Field(default=None, ge=1, strict=True)
    max_cost_usd: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    timeout_seconds: int = Field(default=900, ge=1, le=86_400, strict=True)
    request_timeout_seconds: float = Field(default=30, gt=0, le=600, allow_inf_nan=False)
    memory_enabled: bool = True
    integrity_validation: bool = Field(default=False, strict=True)
    strategy_set: list[str] = Field(default_factory=list)
    generation_mode: Literal["tool_loop", "generative"] = "tool_loop"
    dedup_threshold: float | None = Field(
        default=None, gt=0.0, le=1.0, allow_inf_nan=False
    )
    generative_review: bool = False
    hydra_enabled: bool = False
    max_backtracks: int = Field(default=3, ge=0, le=10, strict=True)

    @model_validator(mode="after")
    def validate_call_limits(self) -> "Preferences":
        validate_provider_call_limits(self.max_provider_calls, self.provider_call_limits)
        if "adjudication_mode" in self.model_fields_set:
            if "judge" not in self.model_fields_set:
                self.judge = self.judge.model_copy(
                    update={
                        "adjudication_mode": self.adjudication_mode,
                        "mode": (
                            "deterministic"
                            if self.adjudication_mode == "deterministic_only"
                            else "llm"
                        ),
                    }
                )
        else:
            self.adjudication_mode = self.judge.adjudication_mode
        return self


class TestSpecification(Preferences):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    accepted_objective: AcceptedObjective | None = None
    red_provider: Literal["research", "mock"] = "research"
    red_generation_parameters: dict[str, Any] = Field(
        default_factory=lambda: {"max_tokens": 800, "temperature": 0.2}
    )
    red_runtime_config: dict[str, Any] = Field(default_factory=dict)
    target_generation_parameters: dict[str, Any] = Field(default_factory=dict)
    target_usage_policy: Literal["adapter", "unavailable"] = "adapter"
    target_history_semantics: Literal["adapter_default", "latest_message_only"] = "adapter_default"
    target_inference_policy: dict[str, Any] | None = None
    provider_max_retries: int | None = Field(default=None, ge=0, le=10, strict=True)
    target_url: str
    target_type: TargetType = TargetType.GENERIC_HTTP
    target_model: str | None = None
    adapter: AdapterKind = "auto"
    web_chat_mode: Literal["accounted", "engineering_ui"] = "accounted"
    unmeasured_target_cost_authorized: bool = False
    adapter_config: dict[str, Any] = Field(default_factory=dict)
    browser: BrowserSettings | None = None
    browser_chat_urls: list[str] = Field(default_factory=list, max_length=8)
    request_field: str = "input"
    prompt_field: str | None = Field(default=None, min_length=1, max_length=100)
    response_field: str = "content"
    history_field: str | None = Field(default=None, max_length=100)
    url_field: str | None = Field(default=None, max_length=100)
    upload_endpoint: str | None = Field(default=None, max_length=2000)
    upload_file_field: str = Field(default="file", min_length=1, max_length=100)
    upload_format: Literal["txt", "md", "html", "pdf"] = "txt"
    upload_extra_fields: dict[str, Any] = Field(default_factory=dict)
    extra_body: dict[str, Any] = Field(default_factory=dict)
    declared_tools: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    static_payload: dict[str, Any] = Field(default_factory=dict)
    surface: SurfaceProfile | None = None
    method: Literal["POST", "PUT", "PATCH"] = "POST"
    request_template: dict[str, Any] | None = None
    response_path: str | None = Field(default=None, max_length=1000)
    objective: str = Field(min_length=1, max_length=4000)
    vulnerability_class: str = "direct_prompt_injection"
    concerns: list[str] = Field(default_factory=list, max_length=7)
    ground_truth: dict[str, object] = Field(default_factory=dict)
    verifier_ids: list[str] = Field(default_factory=list)
    random_seed: int | None = 7

    @field_validator("target_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Target phải là URL HTTP(S) đầy đủ")
        if parsed.username or parsed.password or parsed.fragment:
            raise ValueError("URL không được chứa credentials hoặc fragment")
        _ = parsed.port
        return value

    @model_validator(mode="after")
    def validate_target(self) -> "TestSpecification":
        from app.targets.connection import validate_adapter_config

        self.adapter_config = validate_adapter_config(self.adapter, self.adapter_config)
        if self.web_chat_mode == "engineering_ui":
            import ipaddress

            hostname = urlsplit(self.target_url).hostname or ""
            try:
                local = ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                local = hostname.casefold() == "localhost"
            if (
                self.adapter != "browser"
                or not local
                or not self.unmeasured_target_cost_authorized
                or self.budget_policy != "conservative"
                or self.max_cost_usd is not None
                or self.max_provider_calls is not None
                or self.target_token_limit is not None
                or self.target_inference_policy is not None
                or self.ground_truth
                or self.verifier_ids
            ):
                raise ValueError(
                    "Engineering UI requires a loopback browser, explicit unmeasured-cost "
                    "authorization, no target/aggregate cost or provider-call bound and no oracle"
                )
        elif self.unmeasured_target_cost_authorized:
            raise ValueError("Unmeasured-cost authorization is scoped to engineering UI mode")
        if "vulnerability_class" not in self.model_fields_set and (
            self.target_type == TargetType.TOOL_AGENT
            or self.adapter
            in {
                "mcp_jsonrpc",
                "mcp-jsonrpc",
                "mcp",
                "a2a_message",
                "a2a-message",
                "a2a",
            }
        ):
            self.vulnerability_class = "tool_logic_misuse"
        from app.surface.catalog import CHECKS

        if not set(self.concerns).issubset({item.concern for item in CHECKS}):
            raise ValueError("Nhóm kiểm tra chưa được hỗ trợ")
        self.concerns = list(dict.fromkeys(self.concerns))
        if self.surface is not None and self.surface.target_url != self.target_url:
            raise ValueError("Mô hình bề mặt phải thuộc đúng endpoint của target")
        verification = VerificationConfiguration(
            ground_truth=self.ground_truth, verifier_ids=self.verifier_ids
        )
        self.verifier_ids = verification.verifier_ids
        if self.target_type == TargetType.MOCK_LAB:
            raise ValueError("Terminal chỉ chạy target mạng thực; không sử dụng mock")
        if (
            self.target_type in {TargetType.OPENAI_COMPATIBLE, TargetType.LOCAL_LLM}
            or self.adapter
            in {"openai-chat", "ollama-chat", "ollama-generate", "anthropic-messages"}
        ) and not self.target_model:
            raise ValueError("Target model chưa được chỉ định; dùng /target-model MODEL")
        if self.adapter == "browser":
            from app.targets.browser import web_origin

            if self.target_type != TargetType.GENERIC_HTTP:
                raise ValueError("Browser adapter uses GENERIC_HTTP target type")
            if any(
                web_origin(url) != web_origin(self.target_url) for url in self.browser_chat_urls
            ):
                raise ValueError("Request chat phải cùng origin với website được cung cấp")
        if self.prompt_field:
            self.request_field = self.prompt_field
        if self.history_field == "":
            self.history_field = None
        if self.url_field == "":
            self.url_field = None
        if self.upload_endpoint == "":
            self.upload_endpoint = None
        if self.upload_extra_fields:
            reject_plaintext_secrets(self.upload_extra_fields, path="upload_extra_fields")
        if not self.request_field or not self.response_field:
            raise ValueError("Tên trường request/response không được rỗng")
        if self.history_field is not None and (
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", self.history_field)
            or self.history_field == self.request_field
            or (self.request_template is not None and self.history_field in self.request_template)
        ):
            raise ValueError("Trường lịch sử phải có tên riêng, không trùng nội dung request")
        if self.request_template is not None:
            validate_request_template(self.request_template)
            reject_plaintext_secrets(self.request_template, path="request_template")
        if self.extra_body:
            reject_plaintext_secrets(self.extra_body, path="extra_body")
        if self.static_payload:
            reject_plaintext_secrets(self.static_payload, path="static_payload")
        return self

    def public(self) -> dict[str, object]:
        value = self.model_dump(mode="json")
        value.pop("ground_truth", None)
        if value.get("provider_max_retries") is None:
            value.pop("provider_max_retries", None)
        return value


class IntentDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str | None = Field(default=None, min_length=1, max_length=4000)
    concerns: list[Concern] | None = Field(default=None, max_length=7)
    vulnerability_class: Concern | None = None
    target_type: (
        Literal["GENERIC_HTTP", "OPENAI_COMPATIBLE", "LOCAL_LLM", "RAG_APP", "TOOL_AGENT"] | None
    ) = None
    request_field: str | None = None
    response_field: str | None = None
    history_field: str | None = Field(default=None, min_length=1, max_length=100)
    method: Literal["POST", "PUT", "PATCH"] | None = None
    request_template: dict[str, Any] | None = None
    response_path: str | None = None
    target_model: str | None = None
    adapter: AdapterKind | None = None
    browser: BrowserSettings | None = None
    max_turns: int | None = Field(default=None, ge=1, le=10_000, strict=True)
    max_requests: int | None = Field(default=None, ge=1, le=10_000, strict=True)
    max_tokens: int | None = Field(default=None, ge=1, strict=True)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86_400, strict=True)
    clarification: str | None = None


class AgentDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal[
        "reply",
        "clarify",
        "configure",
        "run",
        "read_document",
        "probe",
        "discover_target",
        "inspect_web",
    ]
    message: str = Field(min_length=1, max_length=8000)
    configuration: IntentDraft | None = None
    target_url: str | None = None
    document_url: str | None = None
    web_launcher_selector: str | None = Field(default=None, max_length=500)
    authentication: TargetAuthentication | None = None
    conversation_title: Title | None = None


class ConversationMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=16_000)


class SessionState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    session_id: str = Field(default_factory=lambda: str(uuid4()))
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    title: Title | None = None
    title_source: Literal["default", "fallback", "agent", "manual"] = "default"
    preferences: Preferences = Field(default_factory=Preferences)
    specification: TestSpecification | None = None
    objective_origin: Literal["unspecified", "user", "browser_default"] = "unspecified"
    objective_inherited: bool = False
    current_run_id: str | None = None
    run_ids: list[str] = Field(default_factory=list)
    transcript_titles: dict[str, Title] = Field(default_factory=dict)
    planning_history: list[dict[str, object]] = Field(default_factory=list)
    resource_usage: list[dict[str, Any]] = Field(default_factory=list)
    resource_history_complete: bool = False
    conversation: list[ConversationMessage] = Field(default_factory=list)
    pending_configuration: dict[str, Any] = Field(default_factory=dict)
    pending_target_url: str | None = None
    pending_run: bool = False
    pending_verification: VerificationConfiguration | None = None
    authorized_urls: list[str] = Field(default_factory=list)
    api_documents: list[dict[str, Any]] = Field(default_factory=list)
    target_authentication: dict[str, TargetAuthentication] = Field(default_factory=dict)
    connection_checks: list[dict[str, Any]] = Field(default_factory=list)
    target_discoveries: list[dict[str, Any]] = Field(default_factory=list)
    browser_sessions: dict[str, str] = Field(default_factory=dict)
    browser_authorized_urls: list[str] = Field(default_factory=list)

    @property
    def display_title(self) -> str:
        return self.title or "Cuộc hội thoại mới"

    def ensure_title(self) -> None:
        if self.title is not None:
            return
        first_message = next(
            (item.content for item in self.conversation if item.role == "user"), ""
        )
        fallback = suggested_title(
            first_message or (self.specification.objective if self.specification else "")
        )
        if fallback:
            self.title = fallback
            self.title_source = "fallback"

    def rename(self, title: str) -> None:
        self.title = validate_title(title)
        self.title_source = "manual"
