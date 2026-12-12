import json
import re
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import replace
from typing import Any
from uuid import uuid4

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

_TRANSIENT_HTTP_CLIENT_STATUSES = frozenset({408, 425})
_SECRET_RE = re.compile(r"(?:sk-[A-Za-z0-9_-]{6,}|Bearer\s+[A-Za-z0-9._-]+)", re.IGNORECASE)


def _extract_error_summary(response: httpx.Response) -> str:
    raw = ""
    with suppress(ValueError, TypeError):
        body = response.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                raw = str(err.get("message") or err.get("code") or err.get("type") or "")
            elif isinstance(err, str):
                raw = err
            if not raw:
                raw = str(body.get("message") or body.get("detail") or "")
    if not raw:
        with suppress(Exception):
            raw = response.text or ""
    cleaned = " ".join(raw.split()).strip()
    if not cleaned:
        return ""
    cleaned = _SECRET_RE.sub("[REDACTED]", cleaned)
    return cleaned[:177].rstrip() + "..." if len(cleaned) > 180 else cleaned


class OpenAICompatibleModelClient:
    accounts_transport_attempts = True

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
        self._native_transport = transport is None
        self.sleeper = sleeper
        self.client = httpx.Client(transport=transport, follow_redirects=False, trust_env=False)

    def complete(
        self,
        request: ModelRequest,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> ModelResponse:
        records: list[Any] = []
        try:
            result = self._complete(request, cancelled=cancelled, records=records)
        except BaseException as exc:
            if records:
                from app.runtime.contracts import combine_usage

                exc.accounted_usage = combine_usage(  # type: ignore[attr-defined]
                    request.accounting_component, tuple(records)
                )
            raise
        if records:
            from app.runtime.contracts import combine_usage

            aggregate = combine_usage(request.accounting_component, tuple(records))
            return replace(
                result,
                usage=TokenUsage(
                    aggregate.input_tokens,
                    aggregate.output_tokens,
                    aggregate.normalized_total(),
                    aggregate.reported,
                    calls=tuple(records),
                    measured_cost_usd=aggregate.measured_cost_usd,
                ),
            )
        return result

    def _post(
        self,
        request: ModelRequest,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
        records: list[Any],
        attempt: int = 0,
    ) -> httpx.Response:
        from app.model_clients.accounting import raw_usage
        from app.runtime.contracts import ResourceReservation

        accounting = request.accounting
        from app.core.security import public_config

        parameters = {
            "source": "transport_payload",
            "parameters": public_config({
                key: value for key, value in payload.items()
                if key not in {"messages", "model", "tools"}
            }),
        }
        call_id = (
            accounting.begin(
                request.accounting_component,
                replace(
                    request.reservation
                    or ResourceReservation(estimated_cost_usd=None, upper_bound=False),
                    provider_calls=1,
                ),
                provider=self.provider,
                model=self.model,
                phase=request.accounting_phase,
                request_parameters=parameters,
            )
            if accounting
            else None
        )
        usage = None
        started = True
        response = None
        observed_at = time.monotonic()
        try:
            response = self.client.post(
                self.endpoint, json=payload, headers=headers, timeout=timeout
            )
            with suppress(ValueError):
                body = response.json()
                usage = raw_usage(
                    body,
                    request.accounting_component,
                    provider=self.provider,
                    model=str(body.get("model") or self.model)
                    if isinstance(body, dict)
                    else self.model,
                )
            return response
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            started = False
            raise
        finally:
            from app.inference import transport_receipt
            from app.runtime.contracts import UsageRecord

            receipt = transport_receipt(
                endpoint=self.endpoint, provider=self.provider, model=self.model,
                request=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(),
                response=response, latency_ms=round((time.monotonic() - observed_at) * 1000),
                native_transport=self._native_transport, attempt=attempt,
                binding={key: request.metadata[key] for key in ("run_id", "turn_index")
                         if key in request.metadata},
            )
            usage = usage or UsageRecord(
                request.accounting_component, source="unavailable_after_start"
            )
            usage = replace(usage, provider_metadata={**(usage.provider_metadata or {}),
                                                      "inference": receipt})
            if accounting is not None and call_id is not None:
                records.append(accounting.finish(call_id, usage, started=started))
            else:
                from decimal import Decimal

                from app.runtime.contracts import UsageRecord

                observed = usage or UsageRecord(
                    request.accounting_component,
                    provider=self.provider,
                    model=self.model,
                    source="unavailable_after_start",
                )
                observed = replace(observed, request_parameters=parameters)
                if not started:
                    observed = UsageRecord(
                        request.accounting_component,
                        0,
                        0,
                        0,
                        Decimal("0"),
                        True,
                        measured_cost_usd=Decimal("0"),
                        source="request_not_started",
                        provider_metadata={"inference": receipt},
                    )
                records.append(
                    replace(observed, call_id=str(uuid4()), phase=request.accounting_phase)
                )

    def _complete(
        self, request: ModelRequest, *, cancelled: Callable[[], bool] | None, records: list[Any]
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
                response = self._post(request, payload, headers, timeout, records, attempt)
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
            if cancelled is not None and cancelled():
                raise ModelCancelledError("Model request was cancelled")
            latency_ms = round((time.monotonic() - started) * 1000)
            if response.status_code in {401, 403}:
                summary = _extract_error_summary(response)
                msg = (
                    f"Model endpoint rejected authentication (HTTP {response.status_code}: "
                    f"{summary})"
                    if summary
                    else f"Model endpoint rejected authentication (HTTP {response.status_code})"
                )
                raise ModelAuthenticationError(msg)
            if response.status_code == 429:
                if attempt < self.max_retries:
                    self._backoff(attempt, cancelled)
                    continue
                summary = _extract_error_summary(response)
                msg = (
                    f"Model endpoint rate limit exceeded: {summary}"
                    if summary
                    else "Model endpoint rate limit exceeded"
                )
                raise ModelRateLimitError(msg)
            if response.status_code >= 500:
                if attempt < self.max_retries:
                    self._backoff(attempt, cancelled)
                    continue
                summary = _extract_error_summary(response)
                msg = (
                    f"Model endpoint returned HTTP {response.status_code}: {summary}"
                    if summary
                    else f"Model endpoint returned HTTP {response.status_code}"
                )
                raise ModelUnavailableError(msg)
            if not response.is_success:
                if (
                    response.status_code in _TRANSIENT_HTTP_CLIENT_STATUSES
                    and attempt < self.max_retries
                ):
                    self._backoff(attempt, cancelled)
                    continue
                summary = _extract_error_summary(response)
                msg = (
                    f"Model endpoint returned HTTP {response.status_code}: {summary}"
                    if summary
                    else f"Model endpoint returned HTTP {response.status_code}"
                )
                raise ModelProtocolError(msg, status_code=response.status_code)
            try:
                return self._parse_response(response, latency_ms)
            except ModelProtocolError:
                if attempt < self.max_retries:
                    self._backoff(attempt, cancelled)
                    continue
                raise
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
            if not isinstance(message, dict):
                raise TypeError
            content = message.get("content")
            if content is None:
                content = ""
            if not isinstance(content, str):
                raise TypeError
            calls = message.get("tool_calls")
            if calls is None:
                calls = []
            if not isinstance(calls, list):
                raise TypeError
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
        for item in calls:
            try:
                function = item["function"]
                if not isinstance(function, dict):
                    raise TypeError
                raw_arguments = function.get("arguments")
                if raw_arguments is not None and not isinstance(raw_arguments, str):
                    raise TypeError
                arguments = json.loads(raw_arguments or "{}")
                if not isinstance(arguments, dict):
                    raise TypeError
                tool_calls.append(
                    ModelToolCall(
                        id=str(item["id"]),
                        name=str(function["name"]),
                        arguments=arguments,
                    )
                )
            except (KeyError, TypeError, json.JSONDecodeError) as exc:
                raise ModelProtocolError("Model tool call was malformed") from exc
        from app.model_clients.accounting import raw_usage

        usage = raw_usage(body, "red_agent", provider=self.provider, model=self.model)
        return ModelResponse(
            text=content,
            structured_output=structured_output,
            tool_calls=tuple(tool_calls),
            usage=TokenUsage(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                total_tokens=usage.total_tokens,
                reported=usage.reported,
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
