from collections.abc import Callable, Sequence
from threading import Lock

from app.model_clients.base import ModelRequest, ModelResponse, TokenUsage
from app.model_clients.errors import ModelCancelledError


class DeterministicMockModelClient:
    def __init__(
        self,
        responses: Sequence[str] = ("deterministic response",),
        *,
        provider: str = "mock",
        model: str = "deterministic-model",
        input_tokens: int = 4,
        output_tokens: int = 4,
        latency_ms: int = 0,
    ) -> None:
        if not responses:
            raise ValueError("At least one deterministic response is required")
        self.responses = tuple(responses)
        self.provider = provider
        self.model = model
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.latency_ms = latency_ms
        self._index = 0
        self._lock = Lock()

    def complete(
        self,
        request: ModelRequest,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> ModelResponse:
        _ = request
        if cancelled is not None and cancelled():
            raise ModelCancelledError("Model request was cancelled")
        with self._lock:
            response = self.responses[min(self._index, len(self.responses) - 1)]
            self._index += 1
        return ModelResponse(
            text=response,
            structured_output=None,
            tool_calls=(),
            usage=TokenUsage(
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                total_tokens=self.input_tokens + self.output_tokens,
                reported=True,
            ),
            latency_ms=self.latency_ms,
            provider=self.provider,
            model=self.model,
            finish_reason="stop",
        )

    def close(self) -> None:
        return None
