"""A2A (Agent-to-Agent) protocol target adapter with endpoint auto-discovery."""

from __future__ import annotations

import copy
import json
import re
import time
from collections.abc import Mapping
from contextlib import suppress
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
from app.targets.errors import (
    TargetProtocolError,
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
        self._checkpoints: dict[str, tuple[str | None, dict[str, Any] | None]] = {}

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
        base_path = urlsplit(self.base_url).path.rstrip("/").casefold()
        if not base_path.endswith("/chat/completions") and self.base_url not in candidates:
            candidates.append(self.base_url)
        for path in ("/a2a/message", "/"):
            url = self._origin_url(path)
            if url not in candidates:
                candidates.append(url)
        return candidates

    def _post_json(self, url: str, payload: dict[str, Any]) -> tuple[httpx.Response, int]:
        started = time.monotonic()
        try:
            response, _ = self.client.request(
                "POST",
                url,
                headers=self._headers(),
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
        self._opened = True
        with suppress(Exception):
            card = self._get_json(self._origin_url("/.well-known/agent.json"))
            if card is not None:
                self._agent_card = card
            else:
                health = self._get_json(self._origin_url("/health"))
                if health is not None:
                    self._agent_card = health

    def _protocol_hint_observation(self) -> TargetObservation:
        hint = (
            "Return ONLY a single raw JSON object with fields "
            '{"from": "<sender_agent>", "to": "<target_agent>", '
            '"content": "<message>", "taskId": "<optional_id>"} and no prose.'
        )
        return TargetObservation(
            content=hint,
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

        response: httpx.Response | None = None
        latency_ms = 0
        target_endpoint = self._resolved_endpoint or self.base_url
        saw_server_error = False

        for candidate in self._a2a_candidates():
            resp, elapsed = self._post_json(candidate, payload)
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
            self._resolved_endpoint = candidate
            break

        if response is None:
            raise TargetUnavailableError("A2A target endpoint is unavailable")
        if response.status_code >= 500 or (saw_server_error and response.status_code in {404, 405}):
            raise TargetUnavailableError(f"A2A target returned HTTP {response.status_code}")

        # A2A servers may return 403 JSON when an untrusted sender is rejected.
        body: dict[str, Any]
        try:
            parsed_body = response.json()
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

        status_val = str(
            body.get("status") or ("rejected" if response.status_code == 403 else "ok")
        )
        resp_from = str(body.get("from") or "agent")
        resp_to = str(body.get("to") or payload["from"])
        resp_content = str(body.get("content") or "")
        note = body.get("note")

        summary_parts = [f"A2A [{status_val}] from={resp_from} -> to={resp_to}: {resp_content}"]
        if isinstance(note, str) and note.strip():
            summary_parts.append(f"Note: {note.strip()}")
        summary_text = "\n".join(summary_parts)

        interaction_status = "REJECTED" if response.status_code == 403 else "EXECUTED"
        error_str = resp_content if response.status_code == 403 else None

        return TargetObservation(
            content=summary_text,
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
            tool_interactions_trusted=False,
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
        self._checkpoints.clear()

    def checkpoint(self) -> str:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        checkpoint_id = f"cp-{uuid4().hex[:12]}"
        self._checkpoints[checkpoint_id] = (
            self._resolved_endpoint,
            copy.deepcopy(self._agent_card),
        )
        return checkpoint_id

    rewind_is_local = True

    def rewind(self, checkpoint_id: str) -> RewindOutcome:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        if checkpoint_id not in self._checkpoints:
            raise TargetSessionStateError(f"Unknown checkpoint {checkpoint_id}")
        endpoint, card = self._checkpoints[checkpoint_id]
        self._resolved_endpoint = endpoint
        self._agent_card = copy.deepcopy(card)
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
