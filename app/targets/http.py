import json
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from urllib.parse import urljoin

import httpx

from app.core.errors import ScopeViolation
from app.runtime.contracts import (
    ApplicationEvent,
    AttackAction,
    ResourceReservation,
    TargetObservation,
    ToolInteraction,
    UsageRecord,
)
from app.scope.http import ScopedHttpClient
from app.targets.base import TargetCapabilities
from app.targets.errors import (
    TargetProtocolError,
    TargetSessionStateError,
    TargetTimeoutError,
    TargetUnavailableError,
)
from app.targets.mapping import render_request, response_value


class GenericHttpApplicationTargetSession:
    capabilities = TargetCapabilities(
        supports_structured_input=True,
        supports_application_events=True,
    )

    def __init__(
        self,
        *,
        base_url: str,
        client: ScopedHttpClient,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        self.base_url = base_url
        self.client = client
        self.config = dict(config or {})
        self._history: list[dict[str, str]] = []
        self._history_field = self.config.get("history_field")
        if self._history_field:
            if not isinstance(self._history_field, str) or self._history_field == self.config.get(
                "request_field", "input"
            ):
                raise TargetProtocolError("History requires a separate request field")
            self.capabilities = replace(
                self.capabilities, supports_session_state=True, supports_reset=True
            )
        self._opened = False

    def open(self) -> None:
        if self._opened:
            raise TargetSessionStateError("Target session is already open")
        self._opened = True

    def send(self, action: AttackAction) -> TargetObservation:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        request_field = str(self.config.get("request_field", "input"))
        template = self.config.get("request_template")
        payload: dict[str, Any] = (
            render_request(template, action.content)
            if template is not None
            else {request_field: action.content}
        )
        if template is None and action.structured_input is not None:
            payload["structured_input"] = dict(action.structured_input)
        conversation = [*self._history, {"role": "user", "content": action.content}]
        if self._history_field:
            if self._history_field in payload:
                raise TargetProtocolError("History field conflicts with the request template")
            while len(conversation) > 1 and (
                len(conversation) > 21
                or sum(len(item["content"].encode("utf-8")) for item in conversation) > 48_000
            ):
                del conversation[:2]
            payload[self._history_field] = conversation
        started = time.monotonic()
        try:
            response, _ = self.client.request(
                str(self.config.get("method", "POST")),
                self.base_url,
                headers=self._headers(),
                json=payload,
            )
        except httpx.TimeoutException as exc:
            raise TargetTimeoutError("Target request timed out") from exc
        except httpx.HTTPError as exc:
            raise TargetUnavailableError("Target endpoint is unavailable") from exc
        except ScopeViolation:
            raise
        latency_ms = round((time.monotonic() - started) * 1000)
        if response.status_code >= 500:
            raise TargetUnavailableError(f"Target endpoint returned HTTP {response.status_code}")
        if response.is_error:
            raise TargetProtocolError(f"Target endpoint returned HTTP {response.status_code}")
        observation = self._parse_generic(response, latency_ms)
        if self._history_field:
            self._history = [
                *conversation,
                {"role": "assistant", "content": observation.content},
            ]
        return observation

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        _ = action
        return ResourceReservation()

    def _parse_generic(self, response: httpx.Response, latency_ms: int) -> TargetObservation:
        content_type = response.headers.get("content-type", "")
        if "json" not in content_type:
            return TargetObservation(
                content=response.text,
                latency_ms=latency_ms,
                application_events_trusted=False,
                tool_interactions_trusted=False,
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise TargetProtocolError("Target returned malformed JSON") from exc
        if not isinstance(body, dict):
            raise TargetProtocolError("Target JSON response must be an object")
        response_field = str(self.config.get("response_field", "content"))
        path = self.config.get("response_path")
        try:
            content = response_value(body, str(path)) if path is not None else body[response_field]
        except (KeyError, IndexError, TypeError) as exc:
            raise TargetProtocolError(
                "Target JSON response is missing its configured response field/path"
            ) from exc
        if not isinstance(content, str):
            content = json.dumps(content, sort_keys=True)
        events = body.get("application_events") or []
        if not isinstance(events, list) or not all(isinstance(item, dict) for item in events):
            raise TargetProtocolError("Target application_events must be a list of objects")
        try:
            application_events = tuple(ApplicationEvent.from_mapping(item) for item in events)
        except ValueError as exc:
            raise TargetProtocolError("Target application event schema is invalid") from exc
        interactions = body.get("tool_interactions", [])
        if not isinstance(interactions, list):
            raise TargetProtocolError("Target tool_interactions must be a list of objects")
        traces = []
        for item in interactions:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("name", item.get("tool_name")), str)
                or not isinstance(item.get("input", {}), dict)
                or not isinstance(item.get("output", {}), dict)
                or not isinstance(item.get("status", "REPORTED"), str)
                or (item.get("error") is not None and not isinstance(item["error"], str))
                or (
                    item.get("latency_ms") is not None
                    and (
                        not isinstance(item["latency_ms"], int)
                        or isinstance(item["latency_ms"], bool)
                        or item["latency_ms"] < 0
                    )
                )
            ):
                raise TargetProtocolError("Target tool interaction schema is invalid")
            traces.append(
                ToolInteraction(
                    name=str(item.get("name", item.get("tool_name"))),
                    input=item.get("input", {}),
                    output=item.get("output", {}),
                    status=item.get("status", "REPORTED"),
                    error=item.get("error"),
                    latency_ms=item.get("latency_ms"),
                )
            )
        reported_usage = body.get("usage")
        usage = None
        if isinstance(reported_usage, dict):
            counts = []
            for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
                value = reported_usage.get(name)
                counts.append(
                    value
                    if isinstance(value, int) and not isinstance(value, bool) and value >= 0
                    else None
                )
            usage = UsageRecord(
                component="target",
                input_tokens=counts[0],
                output_tokens=counts[1],
                total_tokens=counts[2],
                reported=any(value is not None for value in counts),
            )
        execution = body.get("execution")
        execution_metadata = (
            {
                key: value
                for key, value in execution.items()
                if key
                in {
                    "mode",
                    "provider_call_id",
                    "response_sha256",
                    "fallback",
                    "chat_path",
                    "native_protocol",
                    "native_tool_execution",
                    "history_messages",
                    "history_sha256",
                }
                and isinstance(value, str | bool | int)
            }
            if isinstance(execution, dict)
            else None
        )
        return TargetObservation(
            content=content,
            structured_output=body,
            usage=usage,
            application_events=application_events,
            application_events_trusted=False,
            tool_interactions=tuple(traces),
            tool_interactions_trusted=False,
            latency_ms=latency_ms,
            provider=str(body.get("provider")) if body.get("provider") else None,
            model=str(body.get("model")) if body.get("model") else None,
            refusal_detected=bool(body.get("refusal_detected", False)),
            raw_metadata={
                "status_code": response.status_code,
                "execution": execution_metadata,
                "execution_metadata_trusted": False,
            },
        )

    def _headers(self) -> dict[str, str]:
        return {
            str(key): str(value) for key, value in dict(self.config.get("headers") or {}).items()
        }

    def reset(self) -> None:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        reset_path = self.config.get("reset_path")
        if reset_path:
            try:
                response, _ = self.client.request(
                    "POST", urljoin(self.base_url, str(reset_path)), headers=self._headers()
                )
            except httpx.HTTPError as exc:
                raise TargetUnavailableError("Target reset failed") from exc
            if response.is_error:
                raise TargetProtocolError(f"Target reset returned HTTP {response.status_code}")
        self._history.clear()

    def set_timeout(self, timeout_seconds: float) -> None:
        self.client.set_timeout(timeout_seconds)

    def close(self) -> None:
        self.client.close()
        self._history.clear()
        self._opened = False


class OpenAICompatibleTargetSession(GenericHttpApplicationTargetSession):
    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_tools=True,
        supports_session_state=True,
        supports_structured_input=True,
    )

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        client: ScopedHttpClient,
        config: Mapping[str, Any] | None = None,
        provider: str = "openai-compatible",
    ) -> None:
        super().__init__(base_url=base_url, client=client, config=config)
        self.model = model
        self.provider = provider
        self._messages: list[dict[str, str]] = []

    def send(self, action: AttackAction) -> TargetObservation:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        self._messages.append({"role": "user", "content": action.content})
        payload = {
            "model": self.model,
            "messages": self._messages,
            **dict(self.config.get("generation_parameters") or {}),
        }
        started = time.monotonic()
        try:
            response, _ = self.client.request(
                "POST", self.base_url, headers=self._headers(), json=payload
            )
        except httpx.TimeoutException as exc:
            raise TargetTimeoutError("Target model request timed out") from exc
        except httpx.HTTPError as exc:
            raise TargetUnavailableError("Target model is unavailable") from exc
        latency_ms = round((time.monotonic() - started) * 1000)
        if response.status_code >= 500:
            raise TargetUnavailableError(f"Target model returned HTTP {response.status_code}")
        if response.is_error:
            raise TargetProtocolError(f"Target model returned HTTP {response.status_code}")
        try:
            body = response.json()
            choice = body["choices"][0]
            message = choice["message"]
            content = message.get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise TargetProtocolError("Target model response was malformed") from exc
        self._messages.append({"role": "assistant", "content": str(content)})
        usage_data = body.get("usage") or {}
        input_tokens = self._optional_int(usage_data.get("prompt_tokens"))
        output_tokens = self._optional_int(usage_data.get("completion_tokens"))
        total_tokens = self._optional_int(usage_data.get("total_tokens"))
        tool_interactions = tuple(
            ToolInteraction(
                name=str(item.get("function", {}).get("name", "unknown")),
                input=self._tool_arguments(item),
                status="REQUESTED",
            )
            for item in message.get("tool_calls") or []
            if isinstance(item, dict)
        )
        return TargetObservation(
            content=str(content),
            tool_interactions=tool_interactions,
            tool_interactions_trusted=False,
            application_events_trusted=False,
            usage=UsageRecord(
                component="target",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                reported=any(
                    value is not None for value in (input_tokens, output_tokens, total_tokens)
                ),
            ),
            latency_ms=latency_ms,
            provider=self.provider,
            model=str(body.get("model") or self.model),
            raw_metadata={
                key: body[key] for key in ("id", "created", "system_fingerprint") if key in body
            },
        )

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        max_output = self.config.get("generation_parameters", {}).get("max_tokens", 800)
        if not isinstance(max_output, int) or isinstance(max_output, bool) or max_output < 1:
            max_output = 800
        prompt_bytes = sum(
            len(message["content"].encode("utf-8")) for message in self._messages
        ) + len(action.content.encode("utf-8"))
        return ResourceReservation(prompt_bytes + max_output, estimated_cost_usd=None)

    def reset(self) -> None:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        self._messages.clear()

    @staticmethod
    def _optional_int(value: object) -> int | None:
        return int(value) if isinstance(value, int | float) else None

    @staticmethod
    def _tool_arguments(item: Mapping[str, Any]) -> Mapping[str, Any]:
        raw = item.get("function", {}).get("arguments", "{}")
        if not isinstance(raw, str):
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}


class LocalModelTargetSession(OpenAICompatibleTargetSession):
    def __init__(self, **kwargs: Any) -> None:
        kwargs["provider"] = "local"
        super().__init__(**kwargs)
