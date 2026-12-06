from datetime import datetime
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.enums import ScopeMode, TargetType
from app.schemas.common import ApiModel, JsonObject


class ScopePolicyConfig(ApiModel):
    mode: ScopeMode = ScopeMode.LOCAL_ONLY
    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_cidrs: list[str] = Field(default_factory=list)
    blocked_ports: list[int] = Field(default_factory=list)
    allowed_schemes: list[str] = Field(default_factory=lambda: ["http", "https"])


class ScopePolicyRead(ScopePolicyConfig):
    id: UUID
    name: str


class TargetCreate(ApiModel):
    name: str = Field(min_length=1, max_length=200)
    type: TargetType
    base_url: str | None = Field(default=None, max_length=2000)
    model: str | None = Field(default=None, max_length=255)
    config: JsonObject = Field(default_factory=dict)
    capabilities: JsonObject = Field(default_factory=dict)
    scope_policy: ScopePolicyConfig = Field(default_factory=ScopePolicyConfig)


class TargetUpdate(ApiModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    base_url: str | None = Field(default=None, max_length=2000)
    model: str | None = Field(default=None, max_length=255)
    config: JsonObject | None = None
    capabilities: JsonObject | None = None
    is_enabled: bool | None = None
    scope_policy: ScopePolicyConfig | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_null_required_fields(cls, value: object) -> object:
        if isinstance(value, dict):
            for name in {"name", "config", "capabilities", "is_enabled", "scope_policy"}:
                if name in value and value[name] is None:
                    raise ValueError(f"Target {name} cannot be null")
        return value


class TargetRead(ApiModel):
    id: UUID
    name: str
    type: TargetType
    base_url: str | None
    model: str | None
    config: JsonObject
    capabilities: JsonObject
    is_enabled: bool
    scope_policy: ScopePolicyRead
    created_at: datetime
    updated_at: datetime


class ScopeValidationResponse(ApiModel):
    target_id: UUID
    policy_id: UUID
    allowed: bool
    reason_codes: list[str] = Field(default_factory=list)
    normalized_destination: str | None = None
    resolved_addresses: list[str] = Field(default_factory=list)


class TargetHealthResponse(ApiModel):
    target_id: UUID
    reachable: bool
    status_code: int | None = None
    latency_ms: int | None = None
    scope: ScopeValidationResponse
    details: JsonObject = Field(default_factory=dict)
