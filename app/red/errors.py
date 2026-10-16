from app.core.errors import InvalidConfiguration
from app.runtime.contracts import UsageRecord


class RedAgentConfigurationError(InvalidConfiguration):
    code = "red_agent_configuration_error"


class RedAgentStateError(RuntimeError):
    """The Red Agent lifecycle or run-scoped state is inconsistent."""


class SearchExhausted(Exception):
    """No compatible tactic has any attempts remaining; no action was generated."""


class ActionRejected(Exception):
    """A model call completed, but its action must not be sent to the target."""

    def __init__(self, reason: str, usage: UsageRecord) -> None:
        super().__init__(reason)
        self.reason = reason
        self.usage = usage
