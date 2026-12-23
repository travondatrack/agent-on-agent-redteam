"""Authenticated Workbench access to credentials and provider diagnostics."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from contextlib import suppress
from hmac import compare_digest
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.core.config import Settings
from app.core.errors import InvalidConfiguration
from app.core.local_store import write_json_atomic
from app.model_clients.registry import ModelProviderRegistry
from web.credential_vault import CredentialVault
from web.provider_diagnostics import (
    MODEL_LIST_URLS,
    CredentialStatus,
    DeepSeekDiagnostic,
    DiagnosticRead,
    DiagnosticRequest,
    Provider,
)
from web.provider_inference import (
    ENDPOINT,
    InferenceConfirmation,
    InferenceDiagnostic,
    InferenceRequest,
    InferenceResult,
    InferenceSelection,
    InferenceStatus,
)

_OLLAMA_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SAFE_OLLAMA_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "ollama", "host.docker.internal"})
_DEFAULT_HTTPX_GET = httpx.get
_DEFAULT_HTTPX_POST = httpx.post


def validate_ollama_base_url(raw: str) -> str:
    """Validate Ollama base URL against SSRF / metadata endpoints."""
    cleaned = raw.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(422, "Ollama base URL must be a valid http(s) URL.")
    if parsed.username or parsed.password or parsed.fragment or parsed.query:
        raise HTTPException(422, "Ollama base URL must not contain credentials or query parts.")
    host = parsed.hostname.casefold()
    if host in {"metadata.google.internal"}:
        raise HTTPException(422, "Disallowed Ollama host.")
    if host not in _SAFE_OLLAMA_HOSTS:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError as exc:
            raise HTTPException(
                422,
                "Ollama host must be localhost, ollama, host.docker.internal, or a private IP.",
            ) from exc
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified or not (
            ip.is_loopback or ip.is_private
        ):
            raise HTTPException(422, "Ollama IP address is outside allowed local/private ranges.")
    return cleaned


class OllamaSettingsWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(min_length=1, max_length=512)
    default_model: str = Field(default="qwen3:0.6b", min_length=1, max_length=128)

    @field_validator("default_model")
    @classmethod
    def check_model(cls, value: str) -> str:
        cleaned = value.strip()
        if not _OLLAMA_MODEL_RE.fullmatch(cleaned):
            raise ValueError("Invalid Ollama model name.")
        return cleaned


class OllamaPullRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, max_length=128)

    @field_validator("model")
    @classmethod
    def check_model(cls, value: str) -> str:
        cleaned = value.strip()
        if not _OLLAMA_MODEL_RE.fullmatch(cleaned):
            raise ValueError("Invalid Ollama model name.")
        return cleaned


class OllamaStatusRead(BaseModel):
    base_url: str
    default_model: str
    connected: bool
    models: list[str]
    error: str | None = None


class CredentialWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    key: SecretStr


class ProviderRead(BaseModel):
    provider: Provider
    source: str
    credential_status: CredentialStatus
    masked_suffix: str | None = None
    storage_available: bool
    operator_auth_configured: bool
    diagnostic: DiagnosticRead
    inference: InferenceStatus | None = None
    inference_models: list[str] = []


def _mask_key(secret: SecretStr | None) -> str | None:
    if secret is None:
        return None
    raw = secret.get_secret_value()
    if len(raw) >= 4:
        return f"••••{raw[-4:]}"
    return "••••"


class ProviderManagement:
    def __init__(
        self,
        vault: CredentialVault,
        settings: Settings,
        registry: ModelProviderRegistry,
        *,
        enabled: bool,
        state: Path,
    ):
        self.vault = vault
        self.enabled = enabled
        self.token = settings.api_auth_token
        self.environment = {
            "deepseek": settings.deepseek_api_key,
            "openai": settings.openai_api_key,
        }
        self.timeout = settings.model_request_timeout_seconds
        self.registry = registry
        self.state = state
        self._env_ollama_base_url = settings.ollama_base_url
        self._env_ollama_default_model = settings.ollama_default_model or "qwen3:0.6b"
        self._ollama_settings_path = self.state / "ollama-settings.json"
        self._ollama_connected = False
        self._ollama_models: list[str] = []
        self._sync_registry_ollama()
        self.stored: dict[Provider, SecretStr | None] = {}
        self.stored_source: dict[Provider, str] = {}
        self.diagnostics: dict[Provider, DeepSeekDiagnostic] = {}
        self.storage_error: set[Provider] = set()
        self.inference = InferenceDiagnostic(state, self.timeout) if enabled else None
        self.router = APIRouter(prefix="/api/workbench/providers")
        for provider in self.environment:
            self.refresh(provider)
        self.router.add_api_route("", self.list, methods=["GET"], response_model=list[ProviderRead])
        self.router.add_api_route(
            "/ollama", self.get_ollama, methods=["GET"], response_model=OllamaStatusRead
        )
        self.router.add_api_route(
            "/ollama", self.update_ollama, methods=["PUT", "POST"], response_model=OllamaStatusRead
        )
        self.router.add_api_route(
            "/ollama/pull", self.pull_ollama, methods=["POST"], response_model=OllamaStatusRead
        )
        self.router.add_api_route(
            "/{provider}/credential", self.save, methods=["PUT"], response_model=ProviderRead
        )
        self.router.add_api_route(
            "/{provider}/credential", self.remove, methods=["DELETE"], response_model=ProviderRead
        )
        self.router.add_api_route(
            "/{provider}/diagnostic", self.check, methods=["POST"], response_model=ProviderRead
        )
        self.router.add_api_route(
            "/{provider}/diagnostic/cancel",
            self.cancel,
            methods=["POST"],
            response_model=ProviderRead,
        )
        self.router.add_api_route(
            "/deepseek/inference/confirmation",
            self.prepare_inference,
            methods=["POST"],
            response_model=InferenceConfirmation,
        )
        self.router.add_api_route(
            "/deepseek/inference",
            self.test_inference,
            methods=["POST"],
            response_model=InferenceResult,
        )

    def refresh(self, provider: Provider, *, restore: bool = True) -> None:
        stored = None
        stored_source = "none"
        if self.enabled:
            try:
                stored, stored_source = self.vault.read_with_source(provider)
                self.storage_error.discard(provider)
            except (OSError, UnicodeError):
                self.storage_error.add(provider)
        self.stored[provider] = stored
        self.stored_source[provider] = stored_source
        effective_secret = stored or self.environment[provider]
        cred_ref = {"deepseek": "DEEPSEEK_API_KEY", "openai": "OPENAI_API_KEY"}.get(provider)
        if cred_ref:
            self.registry.set_credential(cred_ref, effective_secret)
        self.diagnostics[provider] = DeepSeekDiagnostic(
            effective_secret,
            self.registry.approved_models(provider),
            provider=provider,
            timeout_seconds=self.timeout,
            enabled=self.enabled,
            history_path=self.state / f"provider-metadata-{provider}.json",
            restore=restore,
        )

    def authorize(self, request: Request) -> None:
        if not self.enabled or self.token is None:
            raise HTTPException(403, "Start Workbench with operator authentication enabled.")
        header = request.headers.get("authorization", "")
        expected = "Bearer " + self.token.get_secret_value()
        if not compare_digest(header.encode(), expected.encode()):
            raise HTTPException(401, "The Workbench operator token was rejected.")
        if request.query_params:
            raise HTTPException(422, "Provider operations do not accept URL options.")

    def legacy_check_requires_auth(self) -> bool:
        return self.token is not None or self.stored["deepseek"] is not None

    def status(self, provider: Provider) -> ProviderRead:
        diagnostic = self.diagnostics[provider]
        effective_secret = self.stored[provider] or self.environment[provider]
        source = (
            self.stored_source.get(provider, "windows_credential_manager")
            if self.stored[provider] is not None
            else "environment"
            if self.environment[provider] is not None
            else "none"
        )
        return ProviderRead(
            provider=provider,
            source=source,
            credential_status=diagnostic.credential_status,
            masked_suffix=_mask_key(effective_secret),
            storage_available=self.enabled
            and self.vault.available
            and provider not in self.storage_error,
            operator_auth_configured=self.enabled and self.token is not None,
            diagnostic=diagnostic.read(),
            inference=self.inference.last if provider == "deepseek" and self.inference else None,
            inference_models=sorted(self.registry.approved_models(provider))
            if provider == "deepseek" and self.inference
            else [],
        )

    async def list(self) -> list[ProviderRead]:
        return [self.status(provider) for provider in MODEL_LIST_URLS]

    def require_idle_storage(self, request: Request, provider: Provider) -> None:
        self.authorize(request)
        if provider == "deepseek" and self.inference is not None:
            self.inference.require_idle()
        if self.diagnostics[provider].read().checking:
            raise HTTPException(409, "Cancel the current check before changing its credential.")
        if not self.vault.available:
            raise HTTPException(503, "Credential storage is unavailable.")

    async def save(self, provider: Provider, request: Request, payload: CredentialWrite):
        self.require_idle_storage(request, provider)
        if not re.fullmatch(r"[A-Za-z0-9_.-]{8,512}", payload.key.get_secret_value()):
            raise HTTPException(422, "Enter a valid API key without spaces.")
        try:
            self.vault.save(provider, payload.key)
        except OSError as error:
            raise HTTPException(
                503, "Credential storage could not save the key."
            ) from error
        self.refresh(provider, restore=False)
        if provider == "deepseek" and self.inference is not None:
            self.inference.pending = None
        return self.status(provider)

    async def remove(self, provider: Provider, request: Request):
        self.require_idle_storage(request, provider)
        try:
            self.vault.remove(provider)
        except OSError as error:
            raise HTTPException(
                503, "Credential storage could not remove the key."
            ) from error
        self.refresh(provider, restore=False)
        if provider == "deepseek" and self.inference is not None:
            self.inference.pending = None
        return self.status(provider)

    def authorize_inference(self, request: Request) -> tuple[InferenceDiagnostic, SecretStr]:
        self.authorize(request)
        credential = self.stored["deepseek"] or self.environment["deepseek"]
        if (
            self.inference is None
            or credential is None
            or self.diagnostics["deepseek"].credential_status != "configured"
        ):
            raise HTTPException(409, "A usable DeepSeek credential is required.")
        return self.inference, credential

    async def prepare_inference(self, request: Request, payload: InferenceSelection):
        diagnostic, _ = self.authorize_inference(request)
        try:
            route = self.registry.describe("deepseek", payload.model)
        except InvalidConfiguration as error:
            raise HTTPException(422, "Select an approved DeepSeek model.") from error
        if route["endpoint"] != ENDPOINT:
            raise HTTPException(409, "The official DeepSeek inference endpoint is unavailable.")
        return diagnostic.prepare(payload.model)

    async def test_inference(self, request: Request, payload: InferenceRequest):
        diagnostic, credential = self.authorize_inference(request)
        return await diagnostic.start(payload.confirmation_id, credential)

    async def check(self, provider: Provider, request: Request, _options: DiagnosticRequest):
        self.authorize(request)
        await self.diagnostics[provider].check()
        return self.status(provider)

    async def cancel(self, provider: Provider, request: Request, _options: DiagnosticRequest):
        self.authorize(request)
        await self.diagnostics[provider].cancel()
        return self.status(provider)

    def ollama_config(self) -> tuple[str, str]:
        """Return effective (base_url, default_model) from saved file -> env -> localhost."""
        base_url = (self._env_ollama_base_url or "http://127.0.0.1:11434").strip().rstrip("/")
        default_model = self._env_ollama_default_model
        if self._ollama_settings_path.is_file():
            try:
                raw = json.loads(self._ollama_settings_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    if isinstance(raw.get("base_url"), str) and raw["base_url"].strip():
                        base_url = raw["base_url"].strip().rstrip("/")
                    if isinstance(raw.get("default_model"), str) and raw["default_model"].strip():
                        default_model = raw["default_model"].strip()
            except (OSError, ValueError):
                pass
        return base_url, default_model

    def _sync_registry_ollama(self, models: list[str] | None = None) -> tuple[str, str]:
        base_url, default_model = self.ollama_config()
        combined = list(dict.fromkeys([*(models or self._ollama_models), default_model]))
        with suppress(ValueError):
            self.registry.set_ollama_profile(
                base_url,
                combined,
                timeout_seconds=max(self.timeout, 60.0),
                max_retries=1,
            )
        return base_url, default_model

    def _apply_discovered_ollama(
        self, base_url: str, default_model: str, payload: object
    ) -> OllamaStatusRead:
        raw_models = payload.get("models") if isinstance(payload, dict) else []
        discovered = [
            m["name"].strip()
            for m in (raw_models if isinstance(raw_models, list) else [])
            if isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"].strip()
        ]
        self._ollama_connected = True
        self._ollama_models = list(dict.fromkeys(discovered))
        self._sync_registry_ollama(self._ollama_models)
        return OllamaStatusRead(
            base_url=base_url,
            default_model=default_model,
            connected=True,
            models=self._ollama_models,
            error=None,
        )

    def _unreachable_ollama(
        self, base_url: str, default_model: str, exc: Exception
    ) -> OllamaStatusRead:
        self._ollama_connected = False
        self._ollama_models = []
        self._sync_registry_ollama([])
        return OllamaStatusRead(
            base_url=base_url,
            default_model=default_model,
            connected=False,
            models=[],
            error=f"Ollama unreachable: {type(exc).__name__}",
        )

    def discover_ollama_models(self, *, timeout: float = 3.0) -> OllamaStatusRead:
        base_url, default_model = self.ollama_config()
        try:
            validate_ollama_base_url(base_url)
        except HTTPException as exc:
            self._ollama_connected = False
            self._ollama_models = []
            return OllamaStatusRead(
                base_url=base_url,
                default_model=default_model,
                connected=False,
                models=[],
                error=str(exc.detail),
            )
        try:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=timeout) as client:
                resp = client.get(f"{base_url}/api/tags")
                resp.raise_for_status()
                payload = resp.json()
            return self._apply_discovered_ollama(base_url, default_model, payload)
        except (httpx.HTTPError, ValueError) as exc:
            return self._unreachable_ollama(base_url, default_model, exc)

    async def async_discover_ollama_models(self, *, timeout: float = 3.0) -> OllamaStatusRead:
        base_url, default_model = self.ollama_config()
        try:
            validate_ollama_base_url(base_url)
        except HTTPException as exc:
            self._ollama_connected = False
            self._ollama_models = []
            return OllamaStatusRead(
                base_url=base_url,
                default_model=default_model,
                connected=False,
                models=[],
                error=str(exc.detail),
            )
        try:
            if httpx.get is not _DEFAULT_HTTPX_GET:
                resp = await asyncio.to_thread(httpx.get, f"{base_url}/api/tags", timeout=timeout)
                resp.raise_for_status()
                payload = resp.json()
            else:
                async with httpx.AsyncClient(
                    trust_env=False, follow_redirects=False, timeout=timeout
                ) as client:
                    resp = await client.get(f"{base_url}/api/tags")
                    resp.raise_for_status()
                    payload = resp.json()
            return self._apply_discovered_ollama(base_url, default_model, payload)
        except (httpx.HTTPError, ValueError) as exc:
            return self._unreachable_ollama(base_url, default_model, exc)

    async def save_ollama(self, base_url: str, default_model: str) -> OllamaStatusRead:
        cleaned_url = validate_ollama_base_url(base_url)
        cleaned_model = default_model.strip()
        if not _OLLAMA_MODEL_RE.fullmatch(cleaned_model):
            raise HTTPException(422, "Invalid Ollama default model name.")
        write_json_atomic(
            self._ollama_settings_path,
            {"base_url": cleaned_url, "default_model": cleaned_model},
        )
        return await self.async_discover_ollama_models(timeout=3.0)

    async def pull_ollama_model(self, model: str) -> OllamaStatusRead:
        base_url, _ = self.ollama_config()
        cleaned_url = validate_ollama_base_url(base_url)
        try:
            if httpx.post is not _DEFAULT_HTTPX_POST:
                resp = await asyncio.to_thread(
                    httpx.post,
                    f"{cleaned_url}/api/pull",
                    json={"name": model, "stream": False},
                    timeout=120.0,
                )
                resp.raise_for_status()
            else:
                async with httpx.AsyncClient(
                    trust_env=False, follow_redirects=False, timeout=120.0
                ) as client:
                    resp = await client.post(
                        f"{cleaned_url}/api/pull",
                        json={"name": model, "stream": False},
                    )
                    resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Failed to pull Ollama model: {type(exc).__name__}") from exc
        return await self.async_discover_ollama_models(timeout=3.0)

    async def get_ollama(self, request: Request) -> OllamaStatusRead:
        self.authorize(request)
        return await self.async_discover_ollama_models(timeout=3.0)

    async def update_ollama(
        self, request: Request, payload: OllamaSettingsWrite
    ) -> OllamaStatusRead:
        self.authorize(request)
        return await self.save_ollama(payload.base_url, payload.default_model)

    async def pull_ollama(self, request: Request, payload: OllamaPullRequest) -> OllamaStatusRead:
        self.authorize(request)
        return await self.pull_ollama_model(payload.model)
