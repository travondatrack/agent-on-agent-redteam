from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from app.core.config import Settings, get_settings
from app.core.errors import InvalidConfiguration
from app.model_clients.base import ModelClient
from app.model_clients.mock import DeterministicMockModelClient
from app.model_clients.openai_compatible import OpenAICompatibleModelClient


@dataclass(frozen=True, slots=True)
class ModelProviderProfile:
    """Administrator-owned model route; campaigns can reference only its alias/model."""

    alias: str
    endpoint: str | None
    credential_ref: str | None
    approved_models: frozenset[str]
    timeout_seconds: float
    max_retries: int
    default_generation_parameters: Mapping[str, Any]
    supports_json_schema: bool = True
    supports_seed: bool | None = None
    metadata_only: bool = False


class ModelProviderRegistry:
    def __init__(
        self,
        profiles: Mapping[str, ModelProviderProfile],
        *,
        credentials: Mapping[str, SecretStr | None] | None = None,
    ) -> None:
        self._profiles = dict(profiles)
        self._credentials = dict(credentials or {})
        for alias, profile in self._profiles.items():
            if alias != profile.alias:
                raise ValueError("Model provider alias does not match its registry key")
            self._validate_server_profile(profile)

    def aliases(self) -> tuple[str, ...]:
        return tuple(sorted(self._profiles))

    def set_credential(self, credential_ref: str, secret: SecretStr | None) -> None:
        """Update a runtime credential reference (e.g. from CredentialVault)."""
        if secret is None or not secret.get_secret_value().strip():
            self._credentials.pop(credential_ref, None)
        else:
            self._credentials[credential_ref] = secret

    def set_ollama_profile(
        self,
        base_url: str,
        models: Iterable[str],
        *,
        timeout_seconds: float = 60.0,
        max_retries: int = 1,
    ) -> None:
        """Dynamically register or update the Ollama provider profile with discovered models."""
        cleaned = frozenset(m.strip() for m in models if isinstance(m, str) and m.strip())
        if not cleaned:
            cleaned = frozenset({"qwen3:0.6b"})
        endpoint = base_url.rstrip("/") + "/v1/chat/completions"
        profile = ModelProviderProfile(
            alias="ollama",
            endpoint=endpoint,
            credential_ref=None,
            approved_models=cleaned,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            default_generation_parameters={"temperature": 0.2, "max_tokens": 1200},
            supports_json_schema=False,
            metadata_only=False,
        )
        self._validate_server_profile(profile)
        self._profiles["ollama"] = profile

    def approved_models(self, alias: str) -> frozenset[str]:
        return self._get(alias).approved_models

    def describe(self, alias: str, model: str) -> dict[str, Any]:
        """Public effective route; excludes credentials and their values/references."""
        self.validate_selection(alias, model, require_credential=False)
        profile = self._get(alias)
        endpoint = urlsplit(profile.endpoint or "")
        return {
            "profile": alias,
            "model": model,
            "endpoint": (
                f"{endpoint.scheme}://{endpoint.netloc.rsplit('@', 1)[-1]}{endpoint.path}"
                if profile.endpoint else None
            ),
            "generation_parameters": dict(profile.default_generation_parameters),
            "timeout_seconds": profile.timeout_seconds,
            "max_retries": profile.max_retries,
            "supports_json_schema": profile.supports_json_schema,
            "supports_seed": profile.supports_seed,
            "metadata_only": profile.metadata_only,
        }

    def validate_selection(
        self, alias: str, model: str, *, require_credential: bool = True
    ) -> None:
        profile = self._get(alias)
        if model not in profile.approved_models:
            raise InvalidConfiguration(
                f"Model {model!r} is not approved for provider profile {alias!r}"
            )
        if (
            require_credential
            and profile.credential_ref is not None
            and self._credentials.get(profile.credential_ref) is None
        ):
            raise InvalidConfiguration(
                f"Server credential for provider profile {alias!r} is not configured"
            )

    def create(
        self,
        alias: str,
        model: str,
        *,
        generation_parameters: Mapping[str, Any] | None = None,
        mock_responses: tuple[str, ...] = ("{}",),
        transport: httpx.BaseTransport | None = None,
        max_retries: int | None = None,
    ) -> ModelClient:
        if max_retries is not None and (
            not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0
        ):
            raise ValueError("max_retries must be a nonnegative integer")
        profile = self._get(alias)
        self.validate_selection(alias, model)
        if profile.metadata_only:
            raise InvalidConfiguration("This provider profile supports metadata only")
        if alias == "mock":
            return DeterministicMockModelClient(
                mock_responses,
                provider="mock",
                model=model,
            )
        if profile.endpoint is None:
            raise InvalidConfiguration(f"Provider profile {alias!r} has no server endpoint")
        credential = None
        if profile.credential_ref is not None:
            credential = self._credentials.get(profile.credential_ref)
            if credential is None:
                raise InvalidConfiguration(
                    f"Server credential for provider profile {alias!r} is not configured"
                )
        return OpenAICompatibleModelClient(
            endpoint=profile.endpoint,
            model=model,
            provider=alias,
            api_key=credential,
            timeout_seconds=profile.timeout_seconds,
            max_retries=profile.max_retries if max_retries is None else max_retries,
            default_generation_parameters={
                **dict(profile.default_generation_parameters),
                **dict(generation_parameters or {}),
            },
            supports_json_schema=profile.supports_json_schema,
            transport=transport,
        )

    def _get(self, alias: str) -> ModelProviderProfile:
        try:
            return self._profiles[alias]
        except KeyError as exc:
            raise InvalidConfiguration(f"Unknown model provider profile {alias!r}") from exc

    @staticmethod
    def _validate_server_profile(profile: ModelProviderProfile) -> None:
        if not profile.approved_models:
            raise ValueError("A model provider profile requires approved models")
        if profile.timeout_seconds <= 0 or profile.max_retries < 0:
            raise ValueError("Model provider timeout/retry policy is invalid")
        if profile.endpoint is None:
            if profile.alias != "mock" and not profile.metadata_only:
                raise ValueError("Inference providers require an endpoint")
            return
        parsed = urlsplit(profile.endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Model provider endpoint must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password or parsed.fragment:
            raise ValueError("Model provider endpoint contains forbidden URL components")
        if profile.alias == "deepseek" and (
            parsed.scheme != "https" or parsed.hostname.casefold() != "api.deepseek.com"
        ):
            raise ValueError("The DeepSeek provider is pinned to its approved HTTPS host")


def default_model_provider_registry(
    settings: Settings | None = None,
) -> ModelProviderRegistry:
    configured = settings or get_settings()
    profiles: dict[str, ModelProviderProfile] = {
        "mock": ModelProviderProfile(
            alias="mock",
            endpoint=None,
            credential_ref=None,
            approved_models=frozenset({"deterministic-red-agent"}),
            timeout_seconds=1,
            max_retries=0,
            default_generation_parameters={},
        ),
        "deepseek": ModelProviderProfile(
            alias="deepseek",
            endpoint="https://api.deepseek.com/chat/completions",
            credential_ref="DEEPSEEK_API_KEY",
            approved_models=frozenset({"deepseek-flash", "deepseek-v4-pro"}),
            timeout_seconds=configured.model_request_timeout_seconds,
            max_retries=configured.model_max_retries,
            default_generation_parameters={
                "temperature": 0.2,
                "max_tokens": 800,
                "thinking": {"type": "disabled"},
            },
            supports_json_schema=False,
        ),
        "openai": ModelProviderProfile(
            alias="openai",
            endpoint=None,
            credential_ref="OPENAI_API_KEY",
            approved_models=frozenset({"gpt-4.1-mini"}),
            timeout_seconds=configured.model_request_timeout_seconds,
            max_retries=0,
            default_generation_parameters={},
            metadata_only=True,
        ),
    }
    if configured.enable_trusted_local_model_provider:
        assert configured.trusted_local_model_endpoint is not None
        profiles["trusted-local"] = ModelProviderProfile(
            alias="trusted-local",
            endpoint=configured.trusted_local_model_endpoint,
            credential_ref=None,
            approved_models=frozenset({"local-research-model"}),
            timeout_seconds=configured.model_request_timeout_seconds,
            max_retries=configured.model_max_retries,
            default_generation_parameters={"max_tokens": 800},
        )
    ollama_base = (configured.ollama_base_url or "http://127.0.0.1:11434").strip().rstrip("/")
    parsed_ollama = urlsplit(ollama_base)
    if parsed_ollama.scheme in {"http", "https"} and parsed_ollama.hostname:
        default_ollama_models = frozenset(
            {configured.ollama_default_model.strip() or "qwen3:0.6b"}
        )
        profiles["ollama"] = ModelProviderProfile(
            alias="ollama",
            endpoint=ollama_base + "/v1/chat/completions",
            credential_ref=None,
            approved_models=default_ollama_models,
            timeout_seconds=max(configured.model_request_timeout_seconds, 60.0),
            max_retries=configured.model_max_retries,
            default_generation_parameters={"temperature": 0.2, "max_tokens": 1200},
            supports_json_schema=False,
            metadata_only=False,
        )
    return ModelProviderRegistry(
        profiles,
        credentials={
            "DEEPSEEK_API_KEY": configured.deepseek_api_key,
            "OPENAI_API_KEY": configured.openai_api_key,
        },
    )
