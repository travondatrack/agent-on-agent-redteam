import ipaddress
from functools import lru_cache

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.enums import ScopeMode


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "agent-redteam-backend"
    app_version: str = "0.2.0"
    app_env: str = "local"
    database_url: str = Field(default="postgresql+psycopg://redteam:redteam@localhost:5432/redteam")
    database_pool_size: int = Field(default=10, ge=1)
    database_max_overflow: int = Field(default=20, ge=0)
    redis_url: str = "redis://localhost:6379/0"
    log_level: str = "INFO"
    model_request_timeout_seconds: float = Field(default=30.0, gt=0)
    model_max_retries: int = Field(default=2, ge=0, le=10)
    red_max_model_calls: int = Field(default=15, ge=1, le=64)
    target_probe_timeout_seconds: float = Field(default=5.0, gt=0)
    execution_lease_seconds: int = Field(default=120, ge=10)
    execution_heartbeat_seconds: int = Field(default=30, ge=1)
    worker_retry_delay_seconds: int = Field(default=5, ge=1)
    broker_connect_timeout_seconds: float = Field(default=2.0, gt=0, le=10)
    scope_default_mode: ScopeMode = ScopeMode.LOCAL_ONLY
    scope_admin_allowed_unsafe_cidrs: list[str] = Field(default_factory=list)
    deepseek_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    api_auth_token: SecretStr | None = None
    trusted_local_model_endpoint: str | None = None
    enable_trusted_local_model_provider: bool = False
    ollama_base_url: str | None = None
    ollama_default_model: str = "qwen3:0.6b"

    @field_validator("deepseek_api_key", "openai_api_key", "api_auth_token", mode="before")
    @classmethod
    def empty_secret_is_unset(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("scope_admin_allowed_unsafe_cidrs")
    @classmethod
    def validate_admin_networks(cls, values: list[str]) -> list[str]:
        try:
            for value in values:
                ipaddress.ip_network(value, strict=False)
        except ValueError as exc:
            raise ValueError("SCOPE_ADMIN_ALLOWED_UNSAFE_CIDRS contains an invalid CIDR") from exc
        return values

    @model_validator(mode="after")
    def validate_deployment_security(self) -> "Settings":
        if self.app_env.casefold() not in {"local", "test"} and self.api_auth_token is None:
            raise ValueError("API_AUTH_TOKEN is required outside local/test environments")
        if self.enable_trusted_local_model_provider and self.app_env.casefold() != "local":
            raise ValueError("The trusted local model provider is restricted to APP_ENV=local")
        if self.enable_trusted_local_model_provider and not self.trusted_local_model_endpoint:
            raise ValueError(
                "TRUSTED_LOCAL_MODEL_ENDPOINT is required when its provider is enabled"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
