from app.core.errors import InvalidConfiguration


class RedAgentConfigurationError(InvalidConfiguration):
    code = "red_agent_configuration_error"


class RedAgentStateError(RuntimeError):
    """The Red Agent lifecycle or run-scoped state is inconsistent."""
