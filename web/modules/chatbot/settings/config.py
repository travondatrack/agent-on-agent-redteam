import json
import math
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.core.config import Settings
from app.core.local_store import write_json_atomic
from app.model_clients.base import ModelClient
from app.model_clients.errors import ModelUnavailableError
from app.model_clients.openai_compatible import OpenAICompatibleModelClient
from app.model_clients.registry import ModelProviderRegistry, default_model_provider_registry

CONVERSATION_TIMEOUT_SECONDS = 120.0
DEFAULT_CHAT_MAX_TOKENS = 8192
DEFAULT_CHAT_COMPOSE_MAX_TOKENS = 8192


def _positive_int_env(name: str, *, default: int | None) -> int | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    cleaned = raw.strip().casefold()
    if cleaned in {"0", "none", "null", "omit"}:
        return None
    try:
        value = int(cleaned)
    except ValueError:
        return default
    return value if value > 0 else default


def _positive_float_env(name: str, *, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def chat_max_tokens() -> int | None:
    return _positive_int_env("AEGIS_CHAT_MAX_TOKENS", default=DEFAULT_CHAT_MAX_TOKENS)


def chat_compose_max_tokens() -> int | None:
    base = chat_max_tokens()
    default = DEFAULT_CHAT_COMPOSE_MAX_TOKENS if base is None else base
    if "AEGIS_CHAT_COMPOSE_MAX_TOKENS" not in os.environ:
        return base
    return _positive_int_env("AEGIS_CHAT_COMPOSE_MAX_TOKENS", default=default)


def chat_timeout_seconds() -> float:
    return _positive_float_env("AEGIS_CHAT_TIMEOUT_SECONDS", default=CONVERSATION_TIMEOUT_SECONDS)


def _enabled(name: str, *, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().casefold() in {"1", "true", "yes", "on"}


def chat_enabled() -> bool:
    return _enabled("AEGIS_CHAT_ENABLED", default=True)


def deepseek_enabled() -> bool:
    return _enabled("AEGIS_CHAT_DEEPSEEK_ENABLED", default=True)


def reports_enabled() -> bool:
    return _enabled("AEGIS_CHAT_DEEPSEEK_REPORTS_ENABLED", default=True)


class ChatbotSettingsData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    llm_enabled: bool = True
    reports_enabled: bool = True
    provider: Literal["auto", "deepseek", "ollama"] = "auto"
    model: str = Field(default="", max_length=160)


class ChatbotSettingsRead(ChatbotSettingsData):
    active_provider: str | None = None
    active_model: str | None = None
    provider_ready: bool = False
    reason: str | None = None


class ChatbotSettingsStore:
    """Atomic file-backed store for dynamic Workbench Chatbot configuration."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.path = state_dir / "chatbot_settings.json"

    def default_data(self) -> ChatbotSettingsData:
        return ChatbotSettingsData(
            enabled=chat_enabled(),
            llm_enabled=deepseek_enabled(),
            reports_enabled=reports_enabled(),
            provider="auto",
            model="",
        )

    def read(self) -> ChatbotSettingsData:
        defaults = self.default_data()
        if not self.path.is_file():
            return defaults
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                merged = {**defaults.model_dump(mode="json"), **raw}
                return ChatbotSettingsData.model_validate(merged)
        except (OSError, ValueError):
            pass
        return defaults

    def save(self, data: ChatbotSettingsData) -> ChatbotSettingsData:
        cleaned = data.model_copy(update={"model": data.model.strip()})
        self.state_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, cleaned.model_dump(mode="json"))
        return cleaned


def _resolve_deepseek_key(settings: Settings, providers: Any | None = None) -> SecretStr | None:
    if providers is not None:
        stored = getattr(providers, "stored", None) or {}
        env = getattr(providers, "environment", None) or {}
        candidate = stored.get("deepseek") or env.get("deepseek")
        if isinstance(candidate, SecretStr) and candidate.get_secret_value().strip():
            return candidate
    if settings.deepseek_api_key and settings.deepseek_api_key.get_secret_value().strip():
        return settings.deepseek_api_key
    if (env_key := os.environ.get("AEGIS_CHAT_DEEPSEEK_API_KEY")) and env_key.strip():
        return SecretStr(env_key.strip())
    return None


def _split_provider_model(raw: str) -> tuple[str | None, str]:
    cleaned = raw.strip()
    if ":" in cleaned:
        prefix, rest = cleaned.split(":", 1)
        if prefix in {"deepseek", "ollama"} and rest.strip():
            return prefix, rest.strip()
    return None, cleaned


def resolve_chatbot_provider(
    chat_cfg: ChatbotSettingsData,
    settings: Settings,
    providers: Any | None = None,
) -> tuple[str | None, str | None, bool, str | None]:
    """Determine (active_provider, active_model, ready, reason) for Chatbot LLM calls."""
    if not chat_cfg.llm_enabled:
        return None, None, False, "llm_disabled"

    has_deepseek = _resolve_deepseek_key(settings, providers) is not None
    ollama_status = None
    if providers is not None and hasattr(providers, "discover_ollama_models"):
        try:
            ollama_status = providers.discover_ollama_models(timeout=1.5)
        except Exception:
            ollama_status = None

    explicit_prefix, bare_model = _split_provider_model(chat_cfg.model)
    effective_provider = chat_cfg.provider
    if effective_provider == "auto" and explicit_prefix is not None:
        effective_provider = explicit_prefix  # type: ignore[assignment]

    if effective_provider == "deepseek":
        model = bare_model or "deepseek-flash"
        if has_deepseek:
            return "deepseek", model, True, None
        return "deepseek", model, False, "deepseek_key_missing"

    if effective_provider == "ollama":
        default_m = (
            ollama_status.default_model
            if ollama_status is not None
            else (settings.ollama_default_model or "qwen3:0.6b")
        )
        model = bare_model or (
            ollama_status.models[0]
            if ollama_status is not None and ollama_status.models
            else default_m
        )
        ready = bool(
            ollama_status is not None
            and ollama_status.connected
            and (not ollama_status.models or model in ollama_status.models)
        )
        return "ollama", model, ready, None if ready else "ollama_unavailable"

    # Auto mode: prefer DeepSeek if configured, otherwise fallback to ready Ollama.
    if has_deepseek:
        return "deepseek", bare_model or "deepseek-flash", True, None
    if ollama_status is not None and ollama_status.connected:
        model = bare_model or (
            ollama_status.models[0] if ollama_status.models else ollama_status.default_model
        )
        return "ollama", model, True, None
    return None, None, False, "no_provider_configured"


def _apply_chat_client_defaults(client: ModelClient, settings: Settings) -> None:
    if not isinstance(client, OpenAICompatibleModelClient):
        return
    timeout = chat_timeout_seconds()
    if os.environ.get("AEGIS_CHAT_TIMEOUT_SECONDS", "").strip():
        client.timeout_seconds = timeout
    elif "model_request_timeout_seconds" not in settings.model_fields_set:
        client.timeout_seconds = timeout
    elif client.timeout_seconds < timeout:
        client.timeout_seconds = timeout
    if chat_max_tokens() is None or chat_compose_max_tokens() is None:
        # Avoid falling back to registry default_generation_parameters["max_tokens"] (e.g. 800).
        client.default_generation_parameters.pop("max_tokens", None)


def create_chat_deepseek_client(
    settings: Settings,
    registry: ModelProviderRegistry,
    *,
    providers: Any | None = None,
    model: str = "deepseek-flash",
) -> ModelClient:
    effective = settings
    effective_registry = registry
    vault_key = _resolve_deepseek_key(settings, providers)
    if vault_key is not None and vault_key != settings.deepseek_api_key:
        effective = settings.model_copy(update={"deepseek_api_key": vault_key})
        effective_registry = default_model_provider_registry(effective)
    client = effective_registry.create("deepseek", model, max_retries=0)
    _apply_chat_client_defaults(client, settings)
    return client


def create_chat_llm_client(
    settings: Settings,
    registry: ModelProviderRegistry,
    *,
    providers: Any | None = None,
    chat_settings_store: ChatbotSettingsStore | None = None,
) -> ModelClient:
    """Create the configured Chatbot LLM client (DeepSeek or Ollama)."""
    cfg = (
        chat_settings_store.read()
        if chat_settings_store is not None
        else ChatbotSettingsData(
            enabled=chat_enabled(),
            llm_enabled=deepseek_enabled(),
            reports_enabled=reports_enabled(),
        )
    )
    if not cfg.llm_enabled:
        raise ModelUnavailableError("Chatbot LLM is disabled in Settings")
    prov, model, _, _ = resolve_chatbot_provider(cfg, settings, providers)
    if prov == "ollama" and model:
        if providers is not None and hasattr(providers, "_sync_registry_ollama"):
            providers._sync_registry_ollama([model])
        client = registry.create("ollama", model, max_retries=0)
        _apply_chat_client_defaults(client, settings)
        return client
    return create_chat_deepseek_client(
        settings,
        registry,
        providers=providers,
        model=model or "deepseek-flash",
    )
