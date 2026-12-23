from typing import Any

from app.runtime.contracts import UsageRecord


class TargetSessionError(Exception):
    """Base error for target-session failures."""

    usage: UsageRecord | None = None

    def __init__(self, message: str = "", *, diagnostics: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics or {}


class TargetTimeoutError(TargetSessionError):
    """The target request exceeded its configured deadline."""


class TargetUnavailableError(TargetSessionError):
    """The target endpoint was unavailable."""


class TargetResponseCorrelationError(TargetSessionError):
    """The response cannot be attributed to the submitted protocol request."""

    code = "TARGET_RESPONSE_CORRELATION_UNAVAILABLE"


class TargetProtocolError(TargetSessionError):
    """The target response did not match the adapter protocol."""

    def __init__(self, message: str, *, diagnostics: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics or {}


class TargetSessionStateError(TargetSessionError):
    """A target lifecycle operation was called in an invalid state."""


class TargetCancelledError(TargetSessionError):
    """Cooperative cancellation interrupted a target operation."""
