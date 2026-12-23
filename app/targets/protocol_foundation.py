"""Standalone protocol foundation: versions, auth config, lifecycle, cancellation, errors.

These primitives separate transport/protocol mechanics from assessment policy,
authorization, and canonical dispatch admission. Configuration readiness never
certifies remote authentication or execution eligibility.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from threading import Event
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

from app.targets.errors import (
    TargetCancelledError,
    TargetProtocolError,
    TargetResponseCorrelationError,
    TargetSessionStateError,
    TargetTimeoutError,
    TargetUnavailableError,
)

MCP_SUPPORTED_VERSIONS: tuple[str, ...] = ("2025-03-26", "2024-11-05")
A2A_SUPPORTED_VERSIONS: tuple[str, ...] = ("0.2.0", "0.1.0")

_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_QUERY_PARAMS = frozenset(
    {
        "api_key",
        "apikey",
        "api-key",
        "token",
        "access_token",
        "access-token",
        "secret",
        "password",
        "passwd",
        "key",
        "auth",
        "authorization",
    }
)
_USERINFO_RE = re.compile(r"(https?://)[^/@\s]+@")
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:api[_-]?key|token|access[_-]?token|secret|password|key|auth)=)[^&\s]+",
    re.IGNORECASE,
)


class ProtocolVersionError(TargetProtocolError):
    """The peer reported or requested an unsupported protocol version."""


class ConnectionLifecycleState(StrEnum):
    DISCONNECTED = "DISCONNECTED"
    OPENING = "OPENING"
    OPEN = "OPEN"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"
    ERROR = "ERROR"


_ALLOWED_TRANSITIONS: dict[ConnectionLifecycleState, frozenset[ConnectionLifecycleState]] = {
    ConnectionLifecycleState.DISCONNECTED: frozenset(
        {
            ConnectionLifecycleState.OPENING,
            ConnectionLifecycleState.CANCELLED,
        }
    ),
    ConnectionLifecycleState.OPENING: frozenset(
        {
            ConnectionLifecycleState.OPEN,
            ConnectionLifecycleState.CANCELLED,
            ConnectionLifecycleState.ERROR,
            ConnectionLifecycleState.CLOSED,
        }
    ),
    ConnectionLifecycleState.OPEN: frozenset(
        {
            ConnectionLifecycleState.CLOSING,
            ConnectionLifecycleState.CANCELLED,
            ConnectionLifecycleState.ERROR,
        }
    ),
    ConnectionLifecycleState.CLOSING: frozenset(
        {
            ConnectionLifecycleState.CLOSED,
            ConnectionLifecycleState.ERROR,
        }
    ),
    ConnectionLifecycleState.CLOSED: frozenset({ConnectionLifecycleState.OPENING}),
    ConnectionLifecycleState.CANCELLED: frozenset({ConnectionLifecycleState.OPENING}),
    ConnectionLifecycleState.ERROR: frozenset(
        {
            ConnectionLifecycleState.CLOSING,
            ConnectionLifecycleState.CLOSED,
            ConnectionLifecycleState.OPENING,
        }
    ),
}


class ConnectionLifecycle:
    """Explicit state machine governing standalone transport lifecycle transitions."""

    def __init__(
        self, initial: ConnectionLifecycleState = ConnectionLifecycleState.DISCONNECTED
    ) -> None:
        self._state = initial

    @property
    def state(self) -> ConnectionLifecycleState:
        return self._state

    def transition(self, target: ConnectionLifecycleState) -> ConnectionLifecycleState:
        if target not in _ALLOWED_TRANSITIONS[self._state]:
            raise TargetSessionStateError(
                f"Invalid connection lifecycle transition: {self._state} -> {target}"
            )
        self._state = target
        return self._state


class CancellationToken:
    """Cooperative, thread-safe cancellation signal for standalone protocol operations."""

    def __init__(self) -> None:
        self._event = Event()
        self._reason: str = ""

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        return self._reason

    def cancel(self, reason: str = "Operation cancelled") -> None:
        if not self._event.is_set():
            self._reason = reason[:200]
            self._event.set()

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise TargetCancelledError(self._reason or "Operation cancelled")


AuthConfigStatus = Literal[
    "unconfigured",
    "configured_unresolved",
    "available_for_probe",
    "invalid",
]


@dataclass(frozen=True, slots=True)
class AuthConfigValidation:
    """Result of validating target auth configuration without certifying remote auth."""

    status: AuthConfigStatus
    header_name: str | None
    issues: tuple[str, ...] = ()
    authentication_verified: Literal[False] = False
    execution_admitted: Literal[False] = False


def redact_secret_text(raw: str) -> str:
    """Redact userinfo, credential query parameters, and bearer tokens from diagnostics."""
    cleaned = _USERINFO_RE.sub(r"\1[redacted]@", raw or "")
    cleaned = _QUERY_SECRET_RE.sub(r"\1[redacted]", cleaned)
    cleaned = re.sub(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}", r"\1 [redacted]", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:237].rstrip() + "..." if len(cleaned) > 240 else cleaned


def validate_endpoint_confidentiality(endpoint_url: str) -> tuple[str, ...]:
    """Return confidentiality violations for an endpoint URL (empty when clean)."""
    issues: list[str] = []
    parsed = urlsplit((endpoint_url or "").strip())
    if parsed.scheme not in {"http", "https"}:
        issues.append("endpoint_scheme_invalid")
    if parsed.username is not None or parsed.password is not None:
        issues.append("endpoint_contains_embedded_credentials")
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        if key.casefold() in _SECRET_QUERY_PARAMS:
            issues.append(f"endpoint_contains_secret_query_param:{key.casefold()}")
    return tuple(issues)


def validate_auth_config(
    *,
    endpoint_url: str,
    auth_header_name: str | None = None,
    auth_env_var: str | None = None,
    env: Mapping[str, str] | None = None,
) -> AuthConfigValidation:
    """Validate auth configuration statically; never marks remote auth or execution ready."""
    issues = list(validate_endpoint_confidentiality(endpoint_url))
    header = (auth_header_name or "Authorization").strip()
    if not header or not _HEADER_NAME_RE.fullmatch(header):
        issues.append("auth_header_name_invalid")
    env_var = (auth_env_var or "").strip()
    if env_var and not _ENV_VAR_RE.fullmatch(env_var):
        issues.append("auth_env_var_invalid")
    if issues:
        return AuthConfigValidation(
            status="invalid",
            header_name=header if _HEADER_NAME_RE.fullmatch(header) else None,
            issues=tuple(issues),
        )
    if not env_var:
        return AuthConfigValidation(status="unconfigured", header_name=header)
    if env is None:
        return AuthConfigValidation(status="configured_unresolved", header_name=header)
    value = env.get(env_var, "")
    if not value or not value.strip():
        return AuthConfigValidation(
            status="configured_unresolved",
            header_name=header,
            issues=("auth_env_var_missing",),
        )
    if any(ord(ch) < 32 or ord(ch) >= 127 for ch in value.strip()):
        return AuthConfigValidation(
            status="invalid",
            header_name=header,
            issues=("auth_secret_contains_control_chars",),
        )
    return AuthConfigValidation(status="available_for_probe", header_name=header)


def negotiate_protocol_version(
    requested: str | None,
    supported: tuple[str, ...],
    *,
    protocol_name: str,
    allow_omitted: bool = False,
) -> str:
    """Return a validated supported protocol version or raise ProtocolVersionError."""
    if requested is None or not str(requested).strip():
        if allow_omitted and supported:
            return supported[0]
        raise ProtocolVersionError(f"{protocol_name} protocol version is required")
    if not isinstance(requested, str):
        raise ProtocolVersionError(f"{protocol_name} protocol version must be a string")
    candidate = requested.strip()
    if candidate not in supported:
        raise ProtocolVersionError(f"Unsupported {protocol_name} protocol version: {candidate!r}")
    return candidate


class ProtocolErrorCategory(StrEnum):
    AUTHENTICATION_REQUIRED = "AUTHENTICATION_REQUIRED"
    AUTHORIZATION_DENIED = "AUTHORIZATION_DENIED"
    CANCELLED = "CANCELLED"
    TIMEOUT = "TIMEOUT"
    UNAVAILABLE = "UNAVAILABLE"
    VERSION_INCOMPATIBLE = "VERSION_INCOMPATIBLE"
    CORRELATION_FAILED = "CORRELATION_FAILED"
    INVALID_STATE = "INVALID_STATE"
    PROTOCOL_ERROR = "PROTOCOL_ERROR"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class ClassifiedProtocolError:
    category: ProtocolErrorCategory
    summary: str
    http_status: int | None = None
    retryable: bool = False
    diagnostics: dict[str, Any] = field(default_factory=dict)


def classify_protocol_error(
    exc: BaseException | None = None,
    *,
    http_status: int | None = None,
) -> ClassifiedProtocolError:
    """Map an exception or HTTP status code into a bounded, redacted error record."""
    if http_status == 401:
        return ClassifiedProtocolError(
            ProtocolErrorCategory.AUTHENTICATION_REQUIRED,
            "Authentication required or rejected (HTTP 401).",
            http_status=401,
        )
    if http_status == 403:
        return ClassifiedProtocolError(
            ProtocolErrorCategory.AUTHORIZATION_DENIED,
            "Access denied (HTTP 403).",
            http_status=403,
        )
    if isinstance(exc, TargetCancelledError):
        return ClassifiedProtocolError(
            ProtocolErrorCategory.CANCELLED,
            redact_secret_text(str(exc) or "Operation cancelled."),
            http_status=http_status,
        )
    if isinstance(exc, TargetTimeoutError):
        return ClassifiedProtocolError(
            ProtocolErrorCategory.TIMEOUT,
            redact_secret_text(str(exc) or "Protocol request timed out."),
            http_status=http_status,
            retryable=True,
        )
    if isinstance(exc, TargetUnavailableError) or (http_status is not None and http_status >= 500):
        return ClassifiedProtocolError(
            ProtocolErrorCategory.UNAVAILABLE,
            redact_secret_text(str(exc) if exc else f"Target unavailable (HTTP {http_status})."),
            http_status=http_status,
            retryable=True,
        )
    if isinstance(exc, ProtocolVersionError):
        return ClassifiedProtocolError(
            ProtocolErrorCategory.VERSION_INCOMPATIBLE,
            redact_secret_text(str(exc)),
            http_status=http_status,
        )
    if isinstance(exc, TargetResponseCorrelationError):
        return ClassifiedProtocolError(
            ProtocolErrorCategory.CORRELATION_FAILED,
            redact_secret_text(str(exc)),
            http_status=http_status,
        )
    if isinstance(exc, TargetSessionStateError):
        return ClassifiedProtocolError(
            ProtocolErrorCategory.INVALID_STATE,
            redact_secret_text(str(exc)),
            http_status=http_status,
        )
    if isinstance(exc, TargetProtocolError):
        return ClassifiedProtocolError(
            ProtocolErrorCategory.PROTOCOL_ERROR,
            redact_secret_text(str(exc)),
            http_status=http_status,
        )
    return ClassifiedProtocolError(
        ProtocolErrorCategory.UNKNOWN,
        redact_secret_text(str(exc) if exc else "Unknown protocol error."),
        http_status=http_status,
    )
