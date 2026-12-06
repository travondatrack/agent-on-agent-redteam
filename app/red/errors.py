from app.core.errors import InvalidConfiguration
from app.domain.enums import StopReason
from app.runtime.contracts import UsageRecord


class RedAgentConfigurationError(InvalidConfiguration):
    code = "red_agent_configuration_error"


class RedAgentStateError(RuntimeError):
    """The Red Agent lifecycle or run-scoped state is inconsistent."""


class ActionRejected(Exception):
    """A model call completed, but its action must not be sent to the target."""

    def __init__(
        self,
        reason: str,
        usage: UsageRecord,
        *,
        stop_reason: StopReason | None = None,
        metadata: dict[str, object] | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.usage = usage
        self.stop_reason = stop_reason
        self.metadata = metadata or {}
