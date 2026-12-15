import os

from pydantic import SecretStr

from app.core.config import Settings
from app.model_clients.base import ModelClient
from app.model_clients.openai_compatible import OpenAICompatibleModelClient
from app.model_clients.registry import ModelProviderRegistry, default_model_provider_registry

CONVERSATION_TIMEOUT_SECONDS = 60.0


def _enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().casefold() in {"1", "true", "yes", "on"}


def chat_enabled() -> bool:
    return _enabled("AEGIS_CHAT_ENABLED")


def deepseek_enabled() -> bool:
    return _enabled("AEGIS_CHAT_DEEPSEEK_ENABLED")


def reports_enabled() -> bool:
    return _enabled("AEGIS_CHAT_DEEPSEEK_REPORTS_ENABLED")


def create_chat_deepseek_client(settings: Settings, registry: ModelProviderRegistry) -> ModelClient:
    # Use the same provider settings as the Workbench. A chat-only installation
    # may still supply its own credential without changing the shared registry.
    if not settings.deepseek_api_key and (key := os.environ.get("AEGIS_CHAT_DEEPSEEK_API_KEY")):
        chat_settings = settings.model_copy(update={"deepseek_api_key": SecretStr(key.strip())})
        registry = default_model_provider_registry(chat_settings)
    client = registry.create("deepseek", "deepseek-flash", max_retries=0)
    # The registry creates a fresh chat client. Its default 30s read timeout would
    # otherwise cut off a conversation before the chat deadline.
    if (
        isinstance(client, OpenAICompatibleModelClient)
        and "model_request_timeout_seconds" not in settings.model_fields_set
    ):
        client.timeout_seconds = CONVERSATION_TIMEOUT_SECONDS
    return client
