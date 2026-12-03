"""Read-only DeepSeek provider diagnostics for the local Workbench."""

import asyncio
import errno
import json
import socket
import ssl
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Literal

import httpx
from httpx import AsyncClient
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.core.local_store import write_json_atomic
from web.outcome_confirmations import read_json, read_local

MODELS_URL = "https://api.deepseek.com/models"
Provider = Literal["deepseek", "openai"]
MODEL_LIST_URLS: dict[Provider, str] = {
    "deepseek": MODELS_URL,
    "openai": "https://api.openai.com/v1/models",
}
MAX_RESPONSE_BYTES = 256 * 1024

DiagnosticStatus = Literal[
    "not_checked",
    "verification_unavailable",
    "metadata_verified",
    "authentication_failed",
    "access_denied",
    "rate_limited",
    "provider_error",
    "network_error",
    "timeout",
    "protocol_error",
    "diagnostic_error",
    "cancelled",
    "interrupted",
]
CredentialStatus = Literal["configured", "missing", "unusable"]
FailureKind = Literal[
    "dns_resolution_failed",
    "tls_certificate_validation_failed",
    "tls_error",
    "socket_permission_denied",
    "connection_refused",
    "connection_reset",
    "connection_unreachable",
    "connection_timeout",
    "read_timeout",
    "write_timeout",
    "pool_timeout",
    "diagnostic_deadline_exceeded",
    "proxy_error",
    "http_protocol_error",
    "os_transport_error",
    "unknown_transport_cause",
]

# Windows reports system or Winsock codes, sometimes through errno.
_SOCKET_FAILURES: dict[int, FailureKind] = {
    errno.EPERM: "socket_permission_denied",
    errno.EACCES: "socket_permission_denied",
    10013: "socket_permission_denied",
    errno.ECONNREFUSED: "connection_refused",
    1225: "connection_refused",
    10061: "connection_refused",
    errno.ECONNRESET: "connection_reset",
    10054: "connection_reset",
    errno.ENETUNREACH: "connection_unreachable",
    errno.EHOSTUNREACH: "connection_unreachable",
    1231: "connection_unreachable",
    1232: "connection_unreachable",
    10051: "connection_unreachable",
    10065: "connection_unreachable",
    errno.ETIMEDOUT: "connection_timeout",
    10060: "connection_timeout",
}
_HTTP_FAILURES: dict[type[BaseException], FailureKind] = {
    httpx.ConnectTimeout: "connection_timeout",
    httpx.ReadTimeout: "read_timeout",
    httpx.WriteTimeout: "write_timeout",
    httpx.PoolTimeout: "pool_timeout",
    TimeoutError: "diagnostic_deadline_exceeded",
    httpx.ProxyError: "proxy_error",
    httpx.ProtocolError: "http_protocol_error",
}


class DiagnosticRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TransportDetail(BaseModel):
    kind: FailureKind
    code: int | None = None


class DiagnosticRead(BaseModel):
    status: DiagnosticStatus
    checking: bool = False
    provider_reachable: bool | None = None
    authentication_verified: bool | None = None
    listed_models: list[str] | None = None
    http_status: int | None = None
    transport_details: list[TransportDetail] = Field(default_factory=list)
    checked_at: datetime | None = None
    started_at: datetime | None = None
    latency_ms: int | None = None
    request_count: Literal[0, 1] | None = 0
    restored: bool = False
    history_unavailable: bool = False


def _transport_details(error: BaseException) -> list[TransportDetail]:
    """Retain typed evidence only, including separate failures from grouped socket attempts."""
    for error_type, kind in _HTTP_FAILURES.items():
        if isinstance(error, error_type):
            return [TransportDetail(kind=kind)]

    pending = [error]
    visited: set[int] = set()
    details: dict[tuple[FailureKind, int | None], TransportDetail] = {}
    while pending:
        cause = pending.pop()
        if id(cause) in visited:
            continue
        visited.add(id(cause))
        if cause.__cause__ is not None:
            pending.append(cause.__cause__)
        if isinstance(cause, BaseExceptionGroup):
            pending.extend(reversed(cause.exceptions))
        if not isinstance(cause, OSError):
            continue

        code = getattr(cause, "winerror", None) or cause.errno
        if isinstance(cause, socket.gaierror):
            kind = "dns_resolution_failed"
        elif isinstance(cause, ssl.SSLCertVerificationError):
            kind = "tls_certificate_validation_failed"
            code = getattr(cause, "verify_code", None)
        elif isinstance(cause, ssl.SSLError):
            kind = "tls_error"
        elif isinstance(cause, PermissionError):
            kind = "socket_permission_denied"
        elif code is not None:
            kind = _SOCKET_FAILURES.get(code, "os_transport_error")
        else:
            continue
        details[kind, code] = TransportDetail(kind=kind, code=code)

    return list(details.values()) or [TransportDetail(kind="unknown_transport_cause")]


class DeepSeekDiagnostic:
    def __init__(
        self,
        credential: SecretStr | None,
        approved_models: frozenset[str],
        *,
        timeout_seconds: float,
        enabled: bool = True,
        history_path: Path | None = None,
        provider: Provider = "deepseek",
        restore: bool = True,
    ):
        self.credential_status: CredentialStatus = "missing"
        if credential is not None:
            token = credential.get_secret_value()
            if not token or not token.isascii() or not token.isprintable() or " " in token:
                self.credential_status = "unusable"
                credential = None
            else:
                self.credential_status = "configured"
        self._credential = credential if enabled else None
        self._approved_models = approved_models
        self._url = MODEL_LIST_URLS[provider]
        self._timeout = min(timeout_seconds, 10.0)
        self._task: asyncio.Task[DiagnosticRead] | None = None
        self._started = 0.0
        self._attempted = False
        self._http_status: int | None = None
        self._history_path = history_path if enabled else None
        self._last = DiagnosticRead(
            status="verification_unavailable" if self._credential is None else "not_checked"
        )
        if restore and self._credential is not None:
            self._restore()
        elif not restore:
            self._save(self._last)

    def read(self) -> DiagnosticRead:
        return self._last.model_copy(deep=True)

    def _restore(self) -> None:
        path = self._history_path
        if path is None:
            return
        try:
            if not path.exists() and not path.is_symlink():
                return
            record = DiagnosticRead.model_validate(read_json(read_local(path, 8192)))
        except (OSError, ValueError, RecursionError):
            self._last.history_unavailable = True
            return
        if record.status == "verification_unavailable":
            return
        if record.checking:
            self._save(
                DiagnosticRead(
                    status="interrupted",
                    started_at=record.started_at,
                    request_count=None,
                    restored=True,
                )
            )
        else:
            self._last = record.model_copy(
                update={
                    "restored": True,
                    "listed_models": sorted(
                        self._approved_models.intersection(record.listed_models)
                    )
                    if record.listed_models is not None
                    else None,
                }
            )

    def _save(self, result: DiagnosticRead) -> None:
        self._last = result
        path = self._history_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink() or path.with_suffix(".json.tmp").is_symlink():
                raise ValueError("Diagnostic history must use a regular state file")
            write_json_atomic(path, result.model_dump(mode="json"))
        except (OSError, ValueError):
            self._last.history_unavailable = True

    async def check(self) -> DiagnosticRead:
        credential = self._credential
        if credential is None or (self._task is not None and not self._task.done()):
            return self.read()
        self._started = monotonic()
        self._attempted = False
        self._http_status = None
        self._save(
            DiagnosticRead(
                status="not_checked",
                checking=True,
                started_at=datetime.now(UTC),
                request_count=None,
            )
        )
        task = asyncio.create_task(self._perform_check(credential))
        self._task = task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled() and not self._last.checking:
                return self.read()
            raise

    async def cancel(self, *, shutdown: bool = False) -> DiagnosticRead:
        task = self._task
        if task is not None and not task.done() and self._last.checking:
            self._finish(
                DiagnosticRead(
                    status="interrupted" if shutdown else "cancelled",
                    provider_reachable=True if self._http_status is not None else None,
                )
            )
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return self.read()

    def _finish(self, result: DiagnosticRead) -> None:
        self._save(
            result.model_copy(
                update={
                    "http_status": self._http_status,
                    "started_at": self._last.started_at,
                    "checked_at": datetime.now(UTC),
                    "latency_ms": round((monotonic() - self._started) * 1000),
                    "request_count": int(self._attempted),
                }
            )
        )

    async def _perform_check(self, credential: SecretStr) -> DiagnosticRead:
        try:
            async with (
                asyncio.timeout(self._timeout),
                AsyncClient(
                    timeout=self._timeout, follow_redirects=False, trust_env=False
                ) as client,
            ):
                self._attempted = True
                async with client.stream(
                    "GET",
                    self._url,
                    headers={
                        "Authorization": f"Bearer {credential.get_secret_value()}",
                        "Accept": "application/json",
                        "Accept-Encoding": "identity",
                    },
                ) as response:
                    self._http_status = response.status_code
                    result = await self._classify(response)
        except (TimeoutError, httpx.RequestError) as error:
            details = _transport_details(error)
            status: DiagnosticStatus = "network_error"
            if isinstance(error, (TimeoutError, httpx.TimeoutException)) or all(
                detail.kind == "connection_timeout" for detail in details
            ):
                status = "timeout"
            elif isinstance(error, httpx.ProtocolError):
                status = "protocol_error"
            result = DiagnosticRead(
                status=status,
                transport_details=details,
                provider_reachable=True if self._http_status is not None else None,
            )
        except Exception:
            result = DiagnosticRead(
                status="diagnostic_error",
                provider_reachable=True if self._http_status is not None else None,
            )
        if self._last.checking:
            self._finish(result)
        return self.read()

    async def _classify(self, response: httpx.Response) -> DiagnosticRead:
        protocol_error = DiagnosticRead(status="protocol_error", provider_reachable=True)
        if response.status_code == 401:
            return DiagnosticRead(
                status="authentication_failed",
                provider_reachable=True,
                authentication_verified=False,
            )
        if response.status_code == 403:
            return DiagnosticRead(status="access_denied", provider_reachable=True)
        if response.status_code == 429:
            return DiagnosticRead(status="rate_limited", provider_reachable=True)
        if response.is_redirect:
            return protocol_error
        if response.status_code != 200:
            return DiagnosticRead(status="provider_error", provider_reachable=True)
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            return protocol_error

        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                return protocol_error
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return protocol_error
        if not isinstance(payload, dict) or payload.get("object") != "list":
            return protocol_error
        models = payload.get("data")
        if not isinstance(models, list) or any(
            not isinstance(model, dict)
            or model.get("object") != "model"
            or not isinstance(model.get("id"), str)
            or not model["id"].strip()
            or not isinstance(model.get("owned_by"), str)
            or not model["owned_by"].strip()
            for model in models
        ):
            return protocol_error
        listed = self._approved_models.intersection(model["id"] for model in models)
        return DiagnosticRead(
            status="metadata_verified",
            provider_reachable=True,
            authentication_verified=True,
            listed_models=sorted(listed),
        )
