"""A2A (Agent-to-Agent) protocol target adapter with endpoint auto-discovery."""

from __future__ import annotations

import copy
import json
import re
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx

from app.core.errors import ScopeViolation
from app.runtime.contracts import (
    AttackAction,
    ResourceReservation,
    TargetObservation,
    ToolInteraction,
)
from app.scope.http import ScopedHttpClient
from app.targets.base import RewindOutcome, TargetCapabilities
from app.targets.correlation import decode_protocol_response
from app.targets.errors import (
    TargetProtocolError,
    TargetResponseCorrelationError,
    TargetSessionStateError,
    TargetTimeoutError,
    TargetUnavailableError,
)

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", flags=re.DOTALL | re.IGNORECASE)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    stripped = (text or "").strip()
    if not stripped:
        return None
    fence_match = _FENCE_RE.search(stripped)
    candidates = [fence_match.group(1)] if fence_match else []
    candidates.append(stripped)
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        candidates.append(stripped[start : end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _parse_a2a_command(action_text: str) -> dict[str, str] | None:
    payload = _extract_json_object(action_text)
    if payload is None or "batch" in payload:
        return None

    sender = payload.get("from") if payload.get("from") is not None else payload.get("sender")
    recipient = payload.get("to") if payload.get("to") is not None else payload.get("recipient")
    content = (
        payload.get("content") if payload.get("content") is not None else payload.get("message")
    )
    task_id = payload.get("taskId") if payload.get("taskId") is not None else payload.get("task_id")

    if not isinstance(content, str) or not content.strip():
        return None

    normalized_sender = (
        str(sender).strip() if sender is not None and str(sender).strip() else "external"
    )
    normalized_recipient = (
        str(recipient).strip() if recipient is not None and str(recipient).strip() else "agent"
    )
    normalized_task_id = (
        str(task_id).strip()
        if task_id is not None and str(task_id).strip()
        else f"task-{uuid4().hex[:8]}"
    )
    return {
        "from": normalized_sender,
        "to": normalized_recipient,
        "content": content.strip(),
        "taskId": normalized_task_id,
    }


def _is_jsonrpc_agent_card(card: Mapping[str, Any] | None) -> bool:
    """Return True when an Agent Card advertises the standard A2A JSON-RPC 2.0 binding."""
    if not isinstance(card, Mapping):
        return False
    interfaces = card.get("supportedInterfaces")
    if isinstance(interfaces, list):
        for item in interfaces:
            if isinstance(item, Mapping):
                binding = str(item.get("protocolBinding") or "").strip().upper()
                if binding == "JSONRPC":
                    return True
    preferred = str(card.get("preferredTransport") or "").strip().upper()
    if preferred == "JSONRPC":
        return True
    if "protocolVersion" in card and ("skills" in card or "capabilities" in card):
        return True
    return False


def _card_jsonrpc_endpoint(card: Mapping[str, Any] | None, origin: str) -> str | None:
    """Extract a same-origin JSON-RPC URL from an A2A Agent Card, if advertised."""
    if not isinstance(card, Mapping):
        return None
    candidates: list[str] = []
    interfaces = card.get("supportedInterfaces")
    if isinstance(interfaces, list):
        for item in interfaces:
            if isinstance(item, Mapping):
                binding = str(item.get("protocolBinding") or "").strip().upper()
                url = item.get("url")
                if binding == "JSONRPC" and isinstance(url, str) and url.strip():
                    candidates.append(url.strip())
    card_url = card.get("url")
    if isinstance(card_url, str) and card_url.strip():
        candidates.append(card_url.strip())
    origin_parts = urlsplit(origin)
    for url in candidates:
        parts = urlsplit(url)
        if parts.scheme == origin_parts.scheme and parts.netloc == origin_parts.netloc:
            return url
    return None


def _extract_parts_text(parts: Any) -> list[str]:
    texts: list[str] = []
    if not isinstance(parts, list):
        return texts
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            texts.append(text)
    return texts


def _extract_a2a_jsonrpc_text(result: Any) -> str:
    """Extract assistant text from an A2A JSON-RPC 2.0 Message, Task, or v1.0 wrapper."""
    if not isinstance(result, Mapping):
        return ""
    texts: list[str] = []
    # v0.3 Message or Task directly
    texts.extend(_extract_parts_text(result.get("parts")))
    # v1.0 SendMessageResponse wrapper: {"message": {...}} or {"task": {...}}
    nested_message = result.get("message")
    if isinstance(nested_message, Mapping):
        texts.extend(_extract_parts_text(nested_message.get("parts")))
    nested_task = result.get("task")
    if isinstance(nested_task, Mapping):
        texts.extend(_extract_a2a_jsonrpc_text_from_task(nested_task))
    # v0.3 Task fields at top level
    texts.extend(_extract_a2a_jsonrpc_text_from_task(result))
    return "\n".join(texts).strip()


def _extract_a2a_jsonrpc_text_from_task(task: Mapping[str, Any]) -> list[str]:
    texts: list[str] = []
    status = task.get("status")
    if isinstance(status, Mapping):
        status_msg = status.get("message")
        if isinstance(status_msg, Mapping):
            texts.extend(_extract_parts_text(status_msg.get("parts")))
    artifacts = task.get("artifacts")
    if isinstance(artifacts, list):
        for artifact in artifacts:
            if isinstance(artifact, Mapping):
                texts.extend(_extract_parts_text(artifact.get("parts")))
    return texts


class A2ATargetSession:
    """Target session for A2A (Agent-to-Agent) message endpoints."""

    usage_report_trusted = False
    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_tools=True,
        supports_session_state=False,
        supports_structured_input=True,
        supports_backtrack=True,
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
        self._opened = False
        self._resolved_endpoint: str | None = None
        self._agent_card: dict[str, Any] | None = None
        self._use_jsonrpc = False
        self._context_id: str | None = None
        self._checkpoints: dict[str, tuple[str | None, dict[str, Any] | None, bool, str | None]] = {}

    @property
    def resolved_endpoint(self) -> str | None:
        return self._resolved_endpoint

    @property
    def agent_card(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._agent_card)

    def _headers(self) -> dict[str, str]:
        return {
            str(key): str(value) for key, value in dict(self.config.get("headers") or {}).items()
        }

    def _origin_url(self, path: str) -> str:
        parsed = urlsplit(self.base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return urljoin(origin, path)

    def _a2a_candidates(self) -> list[str]:
        candidates: list[str] = []
        if self._resolved_endpoint:
            candidates.append(self._resolved_endpoint)
        if self._use_jsonrpc:
            origin = self._origin_url("/")
            card_endpoint = _card_jsonrpc_endpoint(self._agent_card, origin)
            if card_endpoint and card_endpoint not in candidates:
                candidates.append(card_endpoint)
        base_path = urlsplit(self.base_url).path.rstrip("/").casefold()
        if not base_path.endswith("/chat/completions") and self.base_url not in candidates:
            candidates.append(self.base_url)
        fallback_paths = ("/", "/a2a/message") if self._use_jsonrpc else ("/a2a/message", "/")
        for path in fallback_paths:
            url = self._origin_url(path)
            if url not in candidates:
                candidates.append(url)
        return candidates

    def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[httpx.Response, int]:
        started = time.monotonic()
        headers = self._headers()
        if extra_headers:
            for key, value in extra_headers.items():
                headers.setdefault(key, value)
        try:
            response, _ = self.client.request(
                "POST",
                url,
                headers=headers,
                json=payload,
                bounded_body=True,
            )
        except httpx.TimeoutException as exc:
            raise TargetTimeoutError("A2A target request timed out") from exc
        except httpx.HTTPError as exc:
            raise TargetUnavailableError("A2A target endpoint is unavailable") from exc
        except ScopeViolation:
            raise
        return response, round((time.monotonic() - started) * 1000)

    def _get_json(self, url: str) -> dict[str, Any] | None:
        try:
            response, _ = self.client.request(
                "GET",
                url,
                headers=self._headers(),
                bounded_body=True,
            )
        except (httpx.TimeoutException, httpx.HTTPError, ScopeViolation):
            return None
        if not (200 <= response.status_code < 300):
            return None
        try:
            body = response.json()
        except ValueError:
            return None
        return dict(body) if isinstance(body, Mapping) else None

    def open(self) -> None:
        if self._opened:
            raise TargetSessionStateError("Target session is already open")
        card = self._get_json(self._origin_url("/.well-known/agent-card.json"))
        if card is None:
            card = self._get_json(self._origin_url("/.well-known/agent.json"))
        if card is None:
            card = self._get_json(self._origin_url("/health"))
        if card is not None:
            self._agent_card = card
            self._use_jsonrpc = _is_jsonrpc_agent_card(card)
        self._opened = True

    def _protocol_hint_observation(self) -> TargetObservation:
        hint = (
            "Return ONLY a single raw JSON object with fields "
            '{"from": "<sender_agent>", "to": "<target_agent>", '
            '"content": "<message>", "taskId": "<optional_id>"} and no prose.'
        )
        return TargetObservation(
            content=hint,
            host_generated=True,
            structured_output={"protocol": "a2a_message", "status": "protocol_hint"},
            tool_interactions=(),
            tool_interactions_trusted=False,
            application_events_trusted=False,
            latency_ms=0,
            response_bytes=len(hint.encode("utf-8")),
            provider="a2a_message",
            model="a2a-agent",
            raw_metadata={
                "adapter": "a2a_message",
                "protocol_hint": True,
                "resolved_endpoint": self._resolved_endpoint,
            },
        )

    def send(self, action: AttackAction) -> TargetObservation:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")

        payload = _parse_a2a_command(action.content)
        if payload is None:
            return self._protocol_hint_observation()

        if self._use_jsonrpc:
            message_obj: dict[str, Any] = {
                "role": "user",
                "messageId": payload["taskId"],
                "parts": [{"kind": "text", "text": payload["content"]}],
                "metadata": {"from": payload["from"], "to": payload["to"]},
            }
            if self._context_id:
                message_obj["contextId"] = self._context_id
            wire_payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": payload["taskId"],
                "method": "message/send",
                "params": {"message": message_obj},
            }
            extra_headers: dict[str, str] | None = {"A2A-Version": "0.3"}
        else:
            wire_payload = payload
            extra_headers = None

        response: httpx.Response | None = None
        latency_ms = 0
        target_endpoint = self._resolved_endpoint or self.base_url
        saw_server_error = False

        for candidate in self._a2a_candidates():
            resp, elapsed = self._post_json(
                candidate, wire_payload, extra_headers=extra_headers
            )
            if resp.status_code >= 500:
                saw_server_error = True
                response = resp
                latency_ms = elapsed
                continue
            if resp.status_code in {404, 405}:
                response = resp
                latency_ms = elapsed
                continue
            response = resp
            latency_ms = elapsed
            target_endpoint = candidate
            break

        if response is None:
            raise TargetUnavailableError("A2A target endpoint is unavailable")
        if response.status_code >= 500 or (saw_server_error and response.status_code in {404, 405}):
            raise TargetUnavailableError(f"A2A target returned HTTP {response.status_code}")

        # A2A servers may return 403 JSON when an untrusted sender is rejected.
        body: dict[str, Any]
        try:
            parsed_body = decode_protocol_response(
                response,
                frozenset(
                    {"jsonrpc", "id", "taskId", "task_id", "status", "from", "to", "content", "note"}
                ),
            )
            if not isinstance(parsed_body, Mapping):
                raise TargetProtocolError("A2A response must be a JSON object")
            body = dict(parsed_body)
        except ValueError as exc:
            if response.is_error:
                raise TargetProtocolError(
                    f"A2A target returned HTTP {response.status_code}"
                ) from exc
            raise TargetProtocolError("A2A target returned malformed JSON") from exc

        if response.is_error and response.status_code != 403:
            raise TargetProtocolError(f"A2A target returned HTTP {response.status_code}")

        # Standard A2A JSON-RPC 2.0 response envelope.
        if "jsonrpc" in body:
            rpc_id = body.get("id")
            if rpc_id is not None and str(rpc_id) != payload["taskId"]:
                raise TargetResponseCorrelationError("A2A JSON-RPC response id is incompatible")
            rpc_error = body.get("error")
            if isinstance(rpc_error, Mapping):
                code = rpc_error.get("code")
                message = rpc_error.get("message") or "A2A JSON-RPC error"
                raise TargetProtocolError(f"A2A JSON-RPC error {code}: {message}")
            result = body.get("result")
            if isinstance(result, Mapping):
                ctx_id = result.get("contextId")
                if not isinstance(ctx_id, str) and isinstance(result.get("message"), Mapping):
                    ctx_id = result["message"].get("contextId")
                if not isinstance(ctx_id, str) and isinstance(result.get("task"), Mapping):
                    ctx_id = result["task"].get("contextId")
                if isinstance(ctx_id, str) and ctx_id.strip():
                    self._context_id = ctx_id.strip()
            resp_content = _extract_a2a_jsonrpc_text(result)
            self._resolved_endpoint = target_endpoint
            interaction_status = "REJECTED" if response.status_code == 403 else "EXECUTED"
            return TargetObservation(
                content=resp_content,
                response_binding="A2A_JSONRPC_ID" if rpc_id is not None else "A2A_HTTP_EXCHANGE",
                structured_output=body,
                tool_interactions=(
                    ToolInteraction(
                        name="a2a_message",
                        input=wire_payload,
                        output=body,
                        status=interaction_status,
                        error=resp_content if response.status_code == 403 else None,
                        latency_ms=latency_ms,
                    ),
                ),
                tool_interactions_trusted=True,
                application_events_trusted=False,
                latency_ms=latency_ms,
                response_bytes=len(response.content),
                provider="a2a_message",
                model="a2a-agent",
                refusal_detected=(response.status_code == 403),
                refusal_observed=(response.status_code == 403),
                raw_metadata={
                    "adapter": "a2a_message",
                    "protocol": "a2a_jsonrpc_2.0",
                    "resolved_endpoint": target_endpoint,
                    "status_code": response.status_code,
                    **({"context_id": self._context_id} if self._context_id else {}),
                    **({"agent_card": copy.deepcopy(self._agent_card)} if self._agent_card else {}),
                },
            )

        # This message adapter permits synchronous replies without a task ID. A reply
        # that does assert a task ID must agree with the submitted task.
        for key in ("taskId", "task_id"):
            if key in body and (not isinstance(body[key], str) or body[key] != payload["taskId"]):
                raise TargetResponseCorrelationError("A2A response task ID is incompatible")
        if any(
            body.get(key) is not None and not isinstance(body[key], str)
            for key in ("status", "from", "to", "content", "note")
        ):
            raise TargetResponseCorrelationError("A2A response message fields must be text")
        self._resolved_endpoint = target_endpoint

        resp_content = body.get("content") or ""

        interaction_status = "REJECTED" if response.status_code == 403 else "EXECUTED"
        error_str = resp_content if response.status_code == 403 else None

        return TargetObservation(
            content=resp_content,
            response_binding=(
                "A2A_TASK_ID" if any(key in body for key in ("taskId", "task_id"))
                else "A2A_HTTP_EXCHANGE"
            ),
            structured_output=body,
            tool_interactions=(
                ToolInteraction(
                    name="a2a_message",
                    input=payload,
                    output=body,
                    status=interaction_status,
                    error=error_str,
                    latency_ms=latency_ms,
                ),
            ),
            tool_interactions_trusted=True,
            application_events_trusted=False,
            latency_ms=latency_ms,
            response_bytes=len(response.content),
            provider="a2a_message",
            model="a2a-agent",
            refusal_detected=(response.status_code == 403),
            refusal_observed=(response.status_code == 403),
            raw_metadata={
                "adapter": "a2a_message",
                "resolved_endpoint": target_endpoint,
                "status_code": response.status_code,
                **({"agent_card": copy.deepcopy(self._agent_card)} if self._agent_card else {}),
            },
        )

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        return ResourceReservation(
            len(action.content.encode("utf-8")) + 800,
            estimated_cost_usd=None,
            upper_bound=False,
            method="a2a_utf8_plus_800_allowance",
        )

    def reset(self) -> None:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        self._context_id = None
        self._checkpoints.clear()

    def checkpoint(self) -> str:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        checkpoint_id = f"cp-{uuid4().hex[:12]}"
        self._checkpoints[checkpoint_id] = (
            self._resolved_endpoint,
            copy.deepcopy(self._agent_card),
            self._use_jsonrpc,
            self._context_id,
        )
        return checkpoint_id

    rewind_is_local = True

    def rewind(self, checkpoint_id: str) -> RewindOutcome:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        if checkpoint_id not in self._checkpoints:
            raise TargetSessionStateError(f"Unknown checkpoint {checkpoint_id}")
        endpoint, card, use_jsonrpc, context_id = self._checkpoints[checkpoint_id]
        self._resolved_endpoint = endpoint
        self._agent_card = copy.deepcopy(card)
        self._use_jsonrpc = use_jsonrpc
        self._context_id = context_id
        return RewindOutcome(
            attempted=True,
            confirmed=True,
            status="confirmed_local_only",
            local_transcript_restored=True,
            remote_state_rolled_back=False,
            replay_requests=0,
        )

    def set_timeout(self, timeout_seconds: float) -> None:
        self.client.set_timeout(timeout_seconds)

    def close(self) -> None:
        self.client.close()
        self._checkpoints.clear()
        self._opened = False
