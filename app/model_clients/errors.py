class ModelClientError(Exception):
    """Base error for provider-neutral model failures."""


class ModelTimeoutError(ModelClientError):
    """The model request exceeded its configured deadline."""


class ModelRateLimitError(ModelClientError):
    """The provider rejected a request because of rate limiting."""


class ModelAuthenticationError(ModelClientError):
    """The provider rejected the configured credential."""


class ModelUnavailableError(ModelClientError):
    """The model endpoint was temporarily unavailable."""


class ModelProtocolError(ModelClientError):
    """The provider response did not match the expected protocol."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ModelCancelledError(ModelClientError):
    """Cooperative cancellation stopped the model request."""
