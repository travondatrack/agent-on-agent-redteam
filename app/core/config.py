from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.enums import ScopeMode


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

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
    target_probe_timeout_seconds: float = Field(default=5.0, gt=0)
    execution_lease_seconds: int = Field(default=120, ge=10)
    execution_heartbeat_seconds: int = Field(default=30, ge=1)
    worker_retry_delay_seconds: int = Field(default=5, ge=1)
    scope_default_mode: ScopeMode = ScopeMode.LOCAL_ONLY


@lru_cache
def get_settings() -> Settings:
    return Settings()
