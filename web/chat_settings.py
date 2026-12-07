import os

from pydantic import SecretStr

from app.core.config import Settings
from app.model_clients.base import ModelClient
from app.model_clients.registry import ModelProviderRegistry, default_model_provider_registry


def _enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().casefold() in {"1", "true", "yes", "on"}


def chat_enabled() -> bool:
    return _enabled("AEGIS_CHAT_ENABLED")


def deepseek_enabled() -> bool:
    return _enabled("AEGIS_CHAT_DEEPSEEK_ENABLED")


def create_chat_deepseek_client(settings: Settings, registry: ModelProviderRegistry) -> ModelClient:
    # A chat-specific key must not become a credential for other Workbench features.
    if key := os.environ.get("AEGIS_CHAT_DEEPSEEK_API_KEY"):
        chat_settings = settings.model_copy(update={"deepseek_api_key": SecretStr(key.strip())})
        registry = default_model_provider_registry(chat_settings)
    return registry.create("deepseek", "deepseek-flash", max_retries=0)
