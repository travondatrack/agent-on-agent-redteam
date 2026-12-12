"""Authenticated Workbench access to credentials and provider diagnostics."""

import re
from hmac import compare_digest
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, SecretStr

from app.core.config import Settings
from app.core.errors import InvalidConfiguration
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
        self.diagnostics[provider] = DeepSeekDiagnostic(
            stored or self.environment[provider],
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
