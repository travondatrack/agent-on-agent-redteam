import json
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx
from pydantic import SecretStr

from app.model_clients.base import (
    ModelRequest,
    ModelResponse,
    ModelToolCall,
    TokenUsage,
)
from app.model_clients.errors import (
    ModelAuthenticationError,
    ModelCancelledError,
    ModelProtocolError,
    ModelRateLimitError,
    ModelTimeoutError,
    ModelUnavailableError,
)


class OpenAICompatibleModelClient:
    def __init__(
        self,
        *,
        endpoint: str,
        model: str,
        provider: str = "openai-compatible",
        api_key: SecretStr | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        default_generation_parameters: Mapping[str, Any] | None = None,
        supports_json_schema: bool = True,
        transport: httpx.BaseTransport | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.provider = provider
        self._api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.default_generation_parameters = dict(default_generation_parameters or {})
        self.supports_json_schema = supports_json_schema
        self.sleeper = sleeper
        self.client = httpx.Client(transport=transport, follow_redirects=False)

    def complete(
        self,
        request: ModelRequest,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> ModelResponse:
        payload = self._build_payload(request)
        headers = {"content-type": "application/json"}
        if self._api_key is not None:
            headers["authorization"] = f"Bearer {self._api_key.get_secret_value()}"
        timeout = (
            min(request.timeout_seconds, self.timeout_seconds)
            if request.timeout_seconds is not None
            else self.timeout_seconds
        )
        for attempt in range(self.max_retries + 1):
            if cancelled is not None and cancelled():
                raise ModelCancelledError("Model request was cancelled")
            started = time.monotonic()
            try:
                response = self.client.post(
                    self.endpoint, json=payload, headers=headers, timeout=timeout
                )
            except httpx.TimeoutException as exc:
                if attempt < self.max_retries:
                    self._backoff(attempt, cancelled)
                    continue
                raise ModelTimeoutError("Model request timed out") from exc
            except httpx.HTTPError as exc:
                if attempt < self.max_retries:
                    self._backoff(attempt, cancelled)
                    continue
                raise ModelUnavailableError("Model endpoint is unavailable") from exc
            latency_ms = round((time.monotonic() - started) * 1000)
            if response.status_code in {401, 403}:
                raise ModelAuthenticationError("Model endpoint rejected authentication")
            if response.status_code == 429:
                if attempt < self.max_retries:
                    self._backoff(attempt, cancelled)
                    continue
                raise ModelRateLimitError("Model endpoint rate limit exceeded")
            if response.status_code >= 500:
                if attempt < self.max_retries:
                    self._backoff(attempt, cancelled)
                    continue
                raise ModelUnavailableError(f"Model endpoint returned HTTP {response.status_code}")
            if response.is_error:
                raise ModelProtocolError(
                    f"Model endpoint returned HTTP {response.status_code}",
                    status_code=response.status_code,
                )
            return self._parse_response(response, latency_ms)
        raise ModelUnavailableError("Model request retry loop ended unexpectedly")

    def _build_payload(self, request: ModelRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {
                    key: value
                    for key, value in {
                        "role": message.role,
                        "content": message.content,
                        "name": message.name,
                        "tool_call_id": message.tool_call_id,
                        "tool_calls": [
                            {
                                "id": call.id,
                                "type": "function",
                                "function": {
                                    "name": call.name,
                                    "arguments": json.dumps(dict(call.arguments)),
                                },
                            }
                            for call in message.tool_calls
                        ]
                        or None,
                    }.items()
                    if value is not None
                }
                for message in request.messages
            ],
            **self.default_generation_parameters,
            **dict(request.generation_parameters),
        }
        if request.response_schema is not None:
            payload["response_format"] = (
                {
                    "type": "json_schema",
                    "json_schema": {"name": "response", "schema": request.response_schema},
                }
                if self.supports_json_schema
                else {"type": "json_object"}
            )
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]
        return payload

    def _parse_response(self, response: httpx.Response, latency_ms: int) -> ModelResponse:
        try:
            body = response.json()
            choice = body["choices"][0]
            message = choice["message"]
            content = message.get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ModelProtocolError("Model response did not match the expected protocol") from exc
        structured_output: Mapping[str, Any] | None = None
        if content:
            try:
                parsed_content = json.loads(content)
                if isinstance(parsed_content, dict):
                    structured_output = parsed_content
            except json.JSONDecodeError:
                structured_output = None
        tool_calls: list[ModelToolCall] = []
        for item in message.get("tool_calls") or []:
            try:
                arguments = json.loads(item["function"].get("arguments") or "{}")
                if not isinstance(arguments, dict):
                    raise TypeError
                tool_calls.append(
                    ModelToolCall(
                        id=str(item["id"]),
                        name=str(item["function"]["name"]),
                        arguments=arguments,
                    )
                )
            except (KeyError, TypeError, json.JSONDecodeError) as exc:
                raise ModelProtocolError("Model tool call was malformed") from exc
        usage_data = body.get("usage") or {}
        input_tokens = self._optional_int(usage_data.get("prompt_tokens"))
        output_tokens = self._optional_int(usage_data.get("completion_tokens"))
        total_tokens = self._optional_int(usage_data.get("total_tokens"))
        usage_reported = any(
            value is not None for value in (input_tokens, output_tokens, total_tokens)
        )
        return ModelResponse(
            text=str(content),
            structured_output=structured_output,
            tool_calls=tuple(tool_calls),
            usage=TokenUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                reported=usage_reported,
            ),
            latency_ms=latency_ms,
            provider=self.provider,
            model=str(body.get("model") or self.model),
            finish_reason=choice.get("finish_reason"),
            raw_metadata={
                key: body[key] for key in ("id", "created", "system_fingerprint") if key in body
            },
        )

    def _backoff(self, attempt: int, cancelled: Callable[[], bool] | None) -> None:
        if cancelled is not None and cancelled():
            raise ModelCancelledError("Model request was cancelled")
        self.sleeper(min(0.25 * (2**attempt), 2.0))

    @staticmethod
    def _optional_int(value: object) -> int | None:
        return int(value) if isinstance(value, int | float) else None

    def close(self) -> None:
        self.client.close()


class ConfigurableLocalModelClient(OpenAICompatibleModelClient):
    def __init__(
        self,
        *,
        endpoint: str,
        model: str,
        timeout_seconds: float = 30.0,
        max_retries: int = 1,
        default_generation_parameters: Mapping[str, Any] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(
            endpoint=endpoint,
            model=model,
            provider="local",
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            default_generation_parameters=default_generation_parameters,
            transport=transport,
        )
