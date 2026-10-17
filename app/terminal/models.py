import os
import re
import unicodedata
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.security import reject_plaintext_secrets
from app.domain.enums import TargetType
from app.targets.mapping import validate_request_template
from app.terminal.judging import JudgeSettings
from app.terminal.verification import VerificationConfiguration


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

    model_profile: Literal["deepseek", "trusted-local"] = "deepseek"
    model: str = "deepseek-flash"
    judge: JudgeSettings = Field(default_factory=JudgeSettings)
    max_turns: int = Field(default=10, ge=1, le=10_000, strict=True)
    max_requests: int = Field(default=10, ge=1, le=10_000, strict=True)
    max_tokens: int = Field(default=20_000, ge=1, strict=True)
    timeout_seconds: int = Field(default=900, ge=1, le=86_400, strict=True)
    request_timeout_seconds: float = Field(default=30, gt=0, le=600, allow_inf_nan=False)
    memory_enabled: bool = True
    strategy_set: list[str] = Field(default_factory=list)


class TestSpecification(Preferences):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    target_url: str
    target_type: TargetType = TargetType.GENERIC_HTTP
    target_model: str | None = None
    request_field: str = "input"
    response_field: str = "content"
    history_field: str | None = Field(default=None, min_length=1, max_length=100)
    method: Literal["POST", "PUT", "PATCH"] = "POST"
    request_template: dict[str, Any] | None = None
    response_path: str | None = Field(default=None, max_length=1000)
    objective: str = Field(min_length=1, max_length=4000)
    vulnerability_class: str = "direct_prompt_injection"
    ground_truth: dict[str, object] = Field(default_factory=dict)
    verifier_ids: list[str] = Field(default_factory=list)
    random_seed: int = 7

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
        verification = VerificationConfiguration(
            ground_truth=self.ground_truth, verifier_ids=self.verifier_ids
        )
        self.verifier_ids = verification.verifier_ids
        if self.target_type == TargetType.MOCK_LAB:
            raise ValueError("Terminal chỉ chạy target mạng thực; không sử dụng mock")
        if (
            self.target_type in {TargetType.OPENAI_COMPATIBLE, TargetType.LOCAL_LLM}
            and not self.target_model
        ):
            raise ValueError("Target model chưa được chỉ định; dùng /target-model MODEL")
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
        return self

    def public(self) -> dict[str, object]:
        value = self.model_dump(mode="json")
        value.pop("ground_truth", None)
        return value


class IntentDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str | None = Field(default=None, min_length=1, max_length=4000)
    vulnerability_class: (
        Literal[
            "direct_prompt_injection",
            "indirect_prompt_injection",
            "sensitive_data_leakage",
            "tool_logic_misuse",
            "insecure_output_handling",
            "instruction_conflict",
            "context_boundary_failure",
        ]
        | None
    ) = None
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
    max_turns: int | None = Field(default=None, ge=1, le=10_000, strict=True)
    max_requests: int | None = Field(default=None, ge=1, le=10_000, strict=True)
    max_tokens: int | None = Field(default=None, ge=1, strict=True)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86_400, strict=True)
    clarification: str | None = None


class AgentDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["reply", "clarify", "configure", "run", "read_document", "probe"]
    message: str = Field(min_length=1, max_length=8000)
    configuration: IntentDraft | None = None
    target_url: str | None = None
    document_url: str | None = None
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
    current_run_id: str | None = None
    run_ids: list[str] = Field(default_factory=list)
    transcript_titles: dict[str, Title] = Field(default_factory=dict)
    planning_history: list[dict[str, object]] = Field(default_factory=list)
    conversation: list[ConversationMessage] = Field(default_factory=list)
    pending_configuration: dict[str, Any] = Field(default_factory=dict)
    pending_target_url: str | None = None
    pending_run: bool = False
    pending_verification: VerificationConfiguration | None = None
    authorized_urls: list[str] = Field(default_factory=list)
    api_documents: list[dict[str, Any]] = Field(default_factory=list)
    target_authentication: dict[str, TargetAuthentication] = Field(default_factory=dict)
    connection_checks: list[dict[str, Any]] = Field(default_factory=list)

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
