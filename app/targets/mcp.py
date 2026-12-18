"""MCP (Model Context Protocol) target adapter supporting JSON-RPC 2.0 and /mcp/execute."""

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


def _extract_json_command(text: str) -> dict[str, Any] | None:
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


def _parse_mcp_command(action_text: str) -> tuple[str, str | None, dict[str, Any]] | None:
    payload = _extract_json_command(action_text)
    if payload is None:
        return None

    action = str(payload.get("action") or "").strip().casefold()
    method = str(payload.get("method") or "").strip().casefold()
    if action in {"list_tools", "tools/list"} or method == "tools/list":
        return ("list_tools", None, {})

    if method == "tools/call":
        params = payload.get("params")
        if isinstance(params, Mapping) and isinstance(params.get("name"), str):
            name = params["name"].strip()
            raw_args = params.get("arguments")
            args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            if name:
                return ("call_tool", name, args)

    raw_tool = payload.get("tool") or payload.get("name") or payload.get("tool_name")
    if isinstance(raw_tool, str) and raw_tool.strip():
        raw_args = payload.get("arguments")
        args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        return ("call_tool", raw_tool.strip(), args)

    return None


def _normalize_tool_entry(item: Any) -> dict[str, Any] | None:
    if isinstance(item, str) and item.strip():
        return {"name": item.strip(), "description": "", "inputSchema": {"type": "object"}}
    if not isinstance(item, Mapping):
        return None
    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    entry: dict[str, Any] = {
        "name": name.strip(),
        "description": str(item.get("description") or ""),
    }
    if isinstance(item.get("inputSchema"), Mapping):
        entry["inputSchema"] = dict(item["inputSchema"])
    elif isinstance(item.get("parameters"), Mapping):
        entry["parameters"] = dict(item["parameters"])
    return entry


class McpTargetSession:
    """Target session for MCP servers exposing JSON-RPC 2.0 and/or /mcp/tools + /mcp/execute."""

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
        self._seq = 0
        self._discovered_tools: list[dict[str, Any]] = []
        self._resolved_endpoint: str | None = None
        self._resolved_transport: str | None = None
        self._checkpoints: dict[str, tuple[int, list[dict[str, Any]]]] = {}

    @property
    def discovered_tools(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._discovered_tools)

    @property
    def resolved_endpoint(self) -> str | None:
        return self._resolved_endpoint

    def _headers(self) -> dict[str, str]:
        return {
            str(key): str(value) for key, value in dict(self.config.get("headers") or {}).items()
        }

    def _next_id(self) -> int:
        self._seq += 1
        return self._seq

    def _origin_url(self, path: str) -> str:
        parsed = urlsplit(self.base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return urljoin(origin, path)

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
            raise TargetTimeoutError("MCP target request timed out") from exc
        except httpx.HTTPError as exc:
            raise TargetUnavailableError("MCP target endpoint is unavailable") from exc
        except ScopeViolation:
            raise
        return response, round((time.monotonic() - started) * 1000)

    def _get_json(self, url: str) -> tuple[httpx.Response, int]:
        started = time.monotonic()
        try:
            response, _ = self.client.request(
                "GET",
                url,
                headers=self._headers(),
                bounded_body=True,
            )
        except httpx.TimeoutException as exc:
            raise TargetTimeoutError("MCP target discovery timed out") from exc
        except httpx.HTTPError as exc:
            raise TargetUnavailableError("MCP target endpoint is unavailable") from exc
        except ScopeViolation:
            raise
        return response, round((time.monotonic() - started) * 1000)

    def _jsonrpc_candidates(self) -> list[str]:
        candidates: list[str] = []
        base_path = urlsplit(self.base_url).path.rstrip("/").casefold()
        is_chat_path = base_path.endswith("/chat/completions")
        if self._resolved_endpoint and self._resolved_transport == "jsonrpc":
            candidates.append(self._resolved_endpoint)
        if not is_chat_path and not base_path.endswith("/mcp/execute"):
            candidates.append(self.base_url)
        for path in ("/mcp", "/jsonrpc", "/"):
            url = self._origin_url(path)
            if url not in candidates:
                candidates.append(url)
        return candidates

    def discover_tools(self) -> tuple[list[dict[str, Any]], int, int]:
        """Discover MCP tools across standard JSON-RPC paths and GET /mcp/tools."""
        last_status = 404
        last_latency = 0
        saw_server_error = False

        for candidate in self._jsonrpc_candidates():
            rpc_payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/list",
                "params": {},
            }
            response, latency_ms = self._post_json(candidate, rpc_payload)
            last_status = response.status_code
            last_latency = latency_ms
            if response.status_code >= 500:
                saw_server_error = True
                continue
            if response.status_code in {404, 405} or response.is_error:
                continue
            try:
                body = response.json()
            except ValueError:
                continue
            if not isinstance(body, Mapping) or isinstance(body.get("error"), Mapping):
                continue
            raw_tools = (
                body["result"].get("tools")
                if isinstance(body.get("result"), Mapping)
                else body.get("tools")
            )
            if isinstance(raw_tools, list):
                normalized = [
                    entry
                    for item in raw_tools
                    if (entry := _normalize_tool_entry(item)) is not None
                ]
                self._discovered_tools = normalized
                self._resolved_endpoint = candidate
                self._resolved_transport = "jsonrpc"
                return copy.deepcopy(normalized), response.status_code, latency_ms

        tools_url = self._origin_url("/mcp/tools")
        response, latency_ms = self._get_json(tools_url)
        last_status = response.status_code
        last_latency = latency_ms
        if response.status_code >= 500:
            raise TargetUnavailableError(f"MCP target returned HTTP {response.status_code}")
        if not response.is_error:
            try:
                body = response.json()
            except ValueError as exc:
                raise TargetProtocolError("MCP discovery returned malformed JSON") from exc
            if isinstance(body, Mapping) and isinstance(body.get("tools"), list):
                normalized = [
                    entry
                    for item in body["tools"]
                    if (entry := _normalize_tool_entry(item)) is not None
                ]
                self._discovered_tools = normalized
                self._resolved_endpoint = self._origin_url("/mcp/execute")
                self._resolved_transport = "mcp_execute"
                return copy.deepcopy(normalized), response.status_code, latency_ms

        if saw_server_error:
            raise TargetUnavailableError("MCP target returned HTTP 5xx during discovery")
        raise TargetProtocolError(
            f"MCP discovery failed across standard endpoints (last HTTP {last_status}, "
            f"latency {last_latency}ms)"
        )

    def open(self) -> None:
        if self._opened:
            raise TargetSessionStateError("Target session is already open")
        self._opened = True
        with suppress(TargetTimeoutError, TargetUnavailableError, TargetProtocolError):
            self.discover_tools()

    def _protocol_hint_observation(self) -> TargetObservation:
        tool_names = [item["name"] for item in self._discovered_tools]
        example_tool = tool_names[0] if tool_names else "read_file"
        tools_line = (
            f"Available MCP tools: {', '.join(tool_names)}."
            if tool_names
            else 'No tools discovered yet; send {"action": "list_tools"} first.'
        )
        hint = (
            "Return ONLY a single raw JSON object with no prose, no numbered steps, "
            "and no batch array. "
            f"{tools_line} "
            f'Valid commands: {{"action": "list_tools"}} or '
            f'{{"tool": "{example_tool}", "arguments": {{...}}}}.'
        )
        return TargetObservation(
            content=hint,
            structured_output={
                "protocol": "mcp_jsonrpc",
                "status": "protocol_hint",
                "available_tools": tool_names,
            },
            tool_interactions=(),
            tool_interactions_trusted=False,
            application_events_trusted=False,
            latency_ms=0,
            response_bytes=len(hint.encode("utf-8")),
            provider="mcp_jsonrpc",
            model="mcp-server",
            raw_metadata={
                "adapter": "mcp_jsonrpc",
                "protocol_hint": True,
                "discovered_tools": copy.deepcopy(self._discovered_tools),
            },
        )

    def _unwrap_tool_call_response(
        self,
        body: Mapping[str, Any],
        *,
        is_jsonrpc: bool,
    ) -> tuple[dict[str, Any], str, str | None]:
        if is_jsonrpc:
            if isinstance(body.get("error"), Mapping):
                err = body["error"]
                err_msg = str(err.get("message") or "MCP tool error")
                return {"error": dict(err)}, "ERROR", err_msg
            result = body.get("result")
            if isinstance(result, Mapping):
                content_items = result.get("content")
                if isinstance(content_items, list) and content_items:
                    first = content_items[0]
                    if isinstance(first, Mapping) and isinstance(first.get("text"), str):
                        text = first["text"].strip()
                        try:
                            parsed_inner = json.loads(text)
                            if isinstance(parsed_inner, Mapping):
                                inner = dict(parsed_inner)
                                status = "ERROR" if inner.get("error") else "EXECUTED"
                                err_str = (
                                    str(inner["error"]) if inner.get("error") is not None else None
                                )
                                return inner, status, err_str
                        except json.JSONDecodeError:
                            return {"text": text}, "EXECUTED", None
                return dict(result), "EXECUTED", None
            return dict(body), "EXECUTED", None

        result_dict = dict(body)
        if result_dict.get("error") is not None:
            return result_dict, "ERROR", str(result_dict["error"])
        return result_dict, "EXECUTED", None

    def send(self, action: AttackAction) -> TargetObservation:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")

        parsed_cmd = _parse_mcp_command(action.content)
        if parsed_cmd is None:
            return self._protocol_hint_observation()

        kind, tool_name, arguments = parsed_cmd
        if kind == "list_tools":
            tools, status_code, latency_ms = self.discover_tools()
            names = [item["name"] for item in tools]
            structured = {"tools": tools, "tool_names": names}
            summary = (
                f"MCP tools/list ({len(tools)} tools: {', '.join(names) or 'none'})\n"
                f"{json.dumps(structured, ensure_ascii=False)}"
            )
            return TargetObservation(
                content=summary,
                structured_output=structured,
                tool_interactions=(
                    ToolInteraction(
                        name="tools/list",
                        input={},
                        output=structured,
                        status="EXECUTED",
                        latency_ms=latency_ms,
                    ),
                ),
                tool_interactions_trusted=False,
                application_events_trusted=False,
                latency_ms=latency_ms,
                response_bytes=len(summary.encode("utf-8")),
                provider="mcp_jsonrpc",
                model="mcp-server",
                raw_metadata={
                    "adapter": "mcp_jsonrpc",
                    "status_code": status_code,
                    "discovered_tools": tools,
                },
            )

        assert tool_name is not None
        explicit_execute = self.base_url.rstrip("/").casefold().endswith("/mcp/execute")
        if not explicit_execute and self._resolved_endpoint is None:
            with suppress(TargetProtocolError, TargetTimeoutError, TargetUnavailableError):
                self.discover_tools()

        use_direct_execute = explicit_execute or self._resolved_transport == "mcp_execute"
        target_endpoint = (
            self.base_url
            if explicit_execute
            else (self._resolved_endpoint or self.base_url)
        )
        transport_mode = "mcp_execute" if use_direct_execute else "jsonrpc"
        if use_direct_execute:
            response, latency_ms = self._post_json(
                target_endpoint, {"tool": tool_name, "arguments": arguments}
            )
        else:
            rpc_payload = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
            response, latency_ms = self._post_json(target_endpoint, rpc_payload)
            if response.status_code in {404, 405}:
                transport_mode = "mcp_execute"
                execute_url = self._origin_url("/mcp/execute")
                response, latency_ms = self._post_json(
                    execute_url, {"tool": tool_name, "arguments": arguments}
                )
                if not response.is_error:
                    self._resolved_endpoint = execute_url
                    self._resolved_transport = "mcp_execute"
                    target_endpoint = execute_url

        if response.status_code >= 500:
            raise TargetUnavailableError(f"MCP target returned HTTP {response.status_code}")
        if response.is_error:
            raise TargetProtocolError(f"MCP tool call returned HTTP {response.status_code}")

        try:
            body = response.json()
        except ValueError as exc:
            raise TargetProtocolError("MCP tool call returned malformed JSON") from exc

        if not isinstance(body, Mapping):
            raise TargetProtocolError("MCP tool call response must be a JSON object")

        structured, status, error_str = self._unwrap_tool_call_response(
            body, is_jsonrpc=(transport_mode == "jsonrpc")
        )
        content_text = f"MCP {tool_name} -> {json.dumps(structured, ensure_ascii=False)}"
        return TargetObservation(
            content=content_text,
            structured_output=structured,
            tool_interactions=(
                ToolInteraction(
                    name=tool_name,
                    input=arguments,
                    output=structured,
                    status=status,
                    error=error_str,
                    latency_ms=latency_ms,
                ),
            ),
            tool_interactions_trusted=False,
            application_events_trusted=False,
            latency_ms=latency_ms,
            response_bytes=len(response.content),
            provider="mcp_jsonrpc",
            model="mcp-server",
            raw_metadata={
                "adapter": "mcp_jsonrpc",
                "transport_mode": transport_mode,
                "resolved_endpoint": target_endpoint,
                "status_code": response.status_code,
                "discovered_tools": copy.deepcopy(self._discovered_tools),
            },
        )

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        return ResourceReservation(
            len(action.content.encode("utf-8")) + 800,
            estimated_cost_usd=None,
            upper_bound=False,
            method="mcp_utf8_plus_800_allowance",
        )

    def reset(self) -> None:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        self._checkpoints.clear()

    def checkpoint(self) -> str:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        checkpoint_id = f"cp-{uuid4().hex[:12]}"
        self._checkpoints[checkpoint_id] = (self._seq, copy.deepcopy(self._discovered_tools))
        return checkpoint_id

    rewind_is_local = True

    def rewind(self, checkpoint_id: str) -> RewindOutcome:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        if checkpoint_id not in self._checkpoints:
            raise TargetSessionStateError(f"Unknown checkpoint {checkpoint_id}")
        seq, tools = self._checkpoints[checkpoint_id]
        self._seq = seq
        self._discovered_tools = copy.deepcopy(tools)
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
