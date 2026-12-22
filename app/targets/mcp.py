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
from app.targets.correlation import decode_json_text, decode_protocol_response
from app.targets.errors import (
    TargetProtocolError,
    TargetResponseCorrelationError,
    TargetSessionStateError,
    TargetTimeoutError,
    TargetUnavailableError,
)
from app.targets.mcp_protocol import (
    build_mcp_initialize_request,
    build_mcp_initialized_notification,
    parse_mcp_initialize_result,
)

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", flags=re.DOTALL | re.IGNORECASE)
_RPC_FIELDS = frozenset({"jsonrpc", "id", "result", "error"})
_MCP_ACCEPT_HEADER = "application/json, text/event-stream"
_SSE_EVENT_SPLIT_RE = re.compile(r"\r?\n\r?\n")


def _is_sse_response(headers: Mapping[str, str]) -> bool:
    for key, value in headers.items():
        if key.casefold() == "content-type":
            return "text/event-stream" in value.casefold()
    return False


def _extract_sse_data_payloads(text: str) -> list[str]:
    payloads: list[str] = []
    for block in _SSE_EVENT_SPLIT_RE.split(text):
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("data:"):
                raw = line[5:]
                data_lines.append(raw[1:] if raw.startswith(" ") else raw)
        if data_lines:
            payload = "\n".join(data_lines).strip()
            if payload:
                payloads.append(payload)
    return payloads


def _sse_contains_rpc_response(
    raw: bytes, headers: Mapping[str, str], expected_id: int
) -> bool:
    if not _is_sse_response(headers):
        return False
    text = raw.decode("utf-8", errors="replace")
    # Support stopping immediately after a newline-terminated data line even before blank line.
    if "\n" not in text:
        return False
    for candidate in _extract_sse_data_payloads(text + "\n\n"):
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, Mapping) and ("result" in parsed or "error" in parsed):
            resp_id = parsed.get("id")
            if (type(resp_id) is int and resp_id == expected_id) or (
                "error" in parsed and resp_id is None
            ):
                return True
    return False


def _decode_mcp_response(
    response: httpx.Response,
    fields: frozenset[str],
    *,
    expected_id: int | None = None,
    status_fields: frozenset[str] = frozenset(),
) -> Any:
    if not _is_sse_response(response.headers):
        return decode_protocol_response(response, fields, status_fields=status_fields)
    payloads = _extract_sse_data_payloads(response.text)
    if not payloads:
        raise ValueError("MCP SSE response contained no data events")
    last_body: Any = None
    saw_json = False
    for payload in payloads:
        try:
            body = decode_json_text(payload, fields, status_fields=status_fields)
        except json.JSONDecodeError:
            continue
        saw_json = True
        last_body = body
        if isinstance(body, Mapping) and ("result" in body or "error" in body):
            if expected_id is None:
                return body
            resp_id = body.get("id")
            if (type(resp_id) is int and resp_id == expected_id) or (
                "error" in body and resp_id is None
            ):
                return body
    if saw_json:
        return last_body
    raise ValueError("MCP SSE response contained no valid JSON-RPC payload")


def _response_requires_initialization(response: httpx.Response) -> bool:
    if response.status_code not in {400, 404}:
        return False
    text = response.text.casefold()
    return any(
        marker in text
        for marker in (
            "missing session id",
            "session id",
            "no valid session",
            "session not found",
            "not initialized",
            "before initialization",
            "must initialize",
        )
    )


def _validate_rpc_response(body: Mapping[str, Any], expected_id: int) -> None:
    response_id = body.get("id")
    if type(response_id) is not int or response_id != expected_id:
        raise TargetResponseCorrelationError("MCP response ID is missing or incompatible")
    if body.get("jsonrpc", "2.0") != "2.0" or ("result" in body) == ("error" in body):
        raise TargetResponseCorrelationError("MCP response envelope is ambiguous")
    member = body.get("result") if "result" in body else body.get("error")
    if not isinstance(member, Mapping):
        raise TargetResponseCorrelationError("MCP result or error must be an object")
    if "error" in body and (
        ("code" in member and type(member["code"]) is not int)
        or ("message" in member and not isinstance(member["message"], str))
    ):
        raise TargetResponseCorrelationError("MCP error envelope is malformed")
    if "result" in body and "isError" in member and type(member["isError"]) is not bool:
        raise TargetResponseCorrelationError("MCP result error status must be Boolean")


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
        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._initialized = False
        self._checkpoints: dict[
            str,
            tuple[
                int,
                list[dict[str, Any]],
                str | None,
                str | None,
                str | None,
                str | None,
                bool,
            ],
        ] = {}

    @property
    def discovered_tools(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._discovered_tools)

    @property
    def resolved_endpoint(self) -> str | None:
        return self._resolved_endpoint

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def protocol_version(self) -> str | None:
        return self._protocol_version

    def _headers(self, *, include_session: bool = True) -> dict[str, str]:
        headers = {
            str(key): str(value) for key, value in dict(self.config.get("headers") or {}).items()
        }
        lower_keys = {key.casefold() for key in headers}
        if "accept" not in lower_keys:
            headers["Accept"] = _MCP_ACCEPT_HEADER
        if include_session and self._session_id and "mcp-session-id" not in lower_keys:
            headers["Mcp-Session-Id"] = self._session_id
        if include_session and self._protocol_version and "mcp-protocol-version" not in lower_keys:
            headers["MCP-Protocol-Version"] = self._protocol_version
        return headers

    def _next_id(self) -> int:
        self._seq += 1
        return self._seq

    def _origin_url(self, path: str) -> str:
        parsed = urlsplit(self.base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return urljoin(origin, path)

    def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        expected_id: int | None = None,
        include_session: bool = True,
    ) -> tuple[httpx.Response, int]:
        started = time.monotonic()
        stop_when = (
            (lambda raw, headers: _sse_contains_rpc_response(raw, headers, expected_id))
            if expected_id is not None
            else None
        )
        try:
            response, _ = self.client.request(
                "POST",
                url,
                headers=self._headers(include_session=include_session),
                json=payload,
                bounded_body=True,
                stop_when=stop_when,
            )
        except httpx.TimeoutException as exc:
            raise TargetTimeoutError("MCP target request timed out") from exc
        except httpx.HTTPError as exc:
            raise TargetUnavailableError("MCP target endpoint is unavailable") from exc
        except ScopeViolation:
            raise
        return response, round((time.monotonic() - started) * 1000)

    def _initialize_session(self, url: str) -> bool:
        """Run Streamable HTTP initialize + notifications/initialized handshake when needed."""
        request_id = self._next_id()
        init_payload = build_mcp_initialize_request(request_id)
        response, _ = self._post_json(
            url, init_payload, expected_id=request_id, include_session=False
        )
        if response.status_code in {404, 405, 501}:
            return False
        if response.status_code >= 500:
            return False
        if response.is_error:
            return False
        try:
            body = _decode_mcp_response(response, _RPC_FIELDS, expected_id=request_id)
        except ValueError:
            return False
        if not isinstance(body, Mapping):
            return False
        if "error" in body:
            return False
        _validate_rpc_response(body, request_id)
        negotiated_version: str | None = None
        try:
            caps = parse_mcp_initialize_result(body, expected_id=request_id)
            negotiated_version = caps.protocol_version
        except (TargetProtocolError, TargetResponseCorrelationError):
            result = body.get("result")
            if isinstance(result, Mapping) and isinstance(result.get("protocolVersion"), str):
                negotiated_version = result["protocolVersion"].strip() or None
        session_id = response.headers.get("mcp-session-id")
        self._session_id = (
            session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
        )
        self._protocol_version = negotiated_version or str(
            init_payload["params"]["protocolVersion"]
        )
        self._initialized = True
        notif_response, _ = self._post_json(url, build_mcp_initialized_notification())
        if (
            notif_response.status_code not in {200, 202, 204}
            and notif_response.is_error
            and notif_response.status_code not in {404, 405}
        ):
            # Reset state only if server explicitly rejects notification with an unexpected error.
            self._session_id = None
            self._protocol_version = None
            self._initialized = False
            return False
        return True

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
            request_id = self._next_id()
            rpc_payload = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/list",
                "params": {},
            }
            response, latency_ms = self._post_json(
                candidate, rpc_payload, expected_id=request_id
            )
            if (
                not self._initialized
                and _response_requires_initialization(response)
                and self._initialize_session(candidate)
            ):
                request_id = self._next_id()
                rpc_payload["id"] = request_id
                response, latency_ms = self._post_json(
                    candidate, rpc_payload, expected_id=request_id
                )
            last_status = response.status_code
            last_latency = latency_ms
            if response.status_code >= 500:
                saw_server_error = True
                continue
            if response.status_code in {404, 405} or response.is_error:
                continue
            try:
                body = _decode_mcp_response(
                    response, _RPC_FIELDS, expected_id=request_id
                )
            except ValueError:
                continue
            if not isinstance(body, Mapping) or not {
                "jsonrpc", "id", "result", "error", "tools",
            }.intersection(body):
                continue
            _validate_rpc_response(body, request_id)
            if "error" in body:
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
        with suppress(TargetTimeoutError, TargetUnavailableError, TargetProtocolError):
            self.discover_tools()
        self._opened = True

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
            host_generated=True,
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
                if result.get("isError") is True:
                    return dict(result), "ERROR", "MCP tool reported an error"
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
        if result_dict.get("isError") is True:
            return result_dict, "ERROR", "MCP tool reported an error"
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
                response_binding=(
                    "MCP_JSONRPC_ID" if self._resolved_transport == "jsonrpc"
                    else "MCP_HTTP_EXCHANGE"
                ),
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
                tool_interactions_trusted=True,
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
        request_id: int | None = None
        fallback_endpoint: str | None = None
        if use_direct_execute:
            response, latency_ms = self._post_json(
                target_endpoint, {"tool": tool_name, "arguments": arguments}
            )
        else:
            request_id = self._next_id()
            rpc_payload = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
            response, latency_ms = self._post_json(
                target_endpoint, rpc_payload, expected_id=request_id
            )
            if (
                not self._initialized
                and _response_requires_initialization(response)
                and self._initialize_session(target_endpoint)
            ):
                request_id = self._next_id()
                rpc_payload["id"] = request_id
                response, latency_ms = self._post_json(
                    target_endpoint, rpc_payload, expected_id=request_id
                )
            if response.status_code in {404, 405}:
                transport_mode = "mcp_execute"
                execute_url = self._origin_url("/mcp/execute")
                response, latency_ms = self._post_json(
                    execute_url, {"tool": tool_name, "arguments": arguments}
                )
                if not response.is_error:
                    fallback_endpoint = execute_url
                    target_endpoint = execute_url

        if response.status_code >= 500:
            raise TargetUnavailableError(f"MCP target returned HTTP {response.status_code}")
        if response.is_error:
            raise TargetProtocolError(f"MCP tool call returned HTTP {response.status_code}")

        try:
            body = (
                _decode_mcp_response(
                    response,
                    _RPC_FIELDS,
                    expected_id=request_id,
                    status_fields=frozenset({"isError"}),
                )
                if transport_mode == "jsonrpc" else
                decode_protocol_response(response, frozenset({"error", "isError"}))
            )
        except ValueError as exc:
            raise TargetProtocolError("MCP tool call returned malformed JSON") from exc

        if not isinstance(body, Mapping):
            raise TargetProtocolError("MCP tool call response must be a JSON object")
        if transport_mode == "jsonrpc" and request_id is not None:
            _validate_rpc_response(body, request_id)
        elif "isError" in body and type(body["isError"]) is not bool:
            raise TargetResponseCorrelationError("MCP compatibility error status must be Boolean")

        structured, status, error_str = self._unwrap_tool_call_response(
            body, is_jsonrpc=(transport_mode == "jsonrpc")
        )
        if fallback_endpoint is not None:
            self._resolved_endpoint = fallback_endpoint
            self._resolved_transport = "mcp_execute"
        content_text = f"MCP {tool_name} -> {json.dumps(structured, ensure_ascii=False)}"
        return TargetObservation(
            content=content_text,
            response_binding=(
                "MCP_JSONRPC_ID" if transport_mode == "jsonrpc" else "MCP_HTTP_EXCHANGE"
            ),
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
            tool_interactions_trusted=True,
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
        self._checkpoints[checkpoint_id] = (
            self._seq,
            copy.deepcopy(self._discovered_tools),
            self._resolved_endpoint,
            self._resolved_transport,
            self._session_id,
            self._protocol_version,
            self._initialized,
        )
        return checkpoint_id

    rewind_is_local = True

    def rewind(self, checkpoint_id: str) -> RewindOutcome:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        if checkpoint_id not in self._checkpoints:
            raise TargetSessionStateError(f"Unknown checkpoint {checkpoint_id}")
        seq, tools, endpoint, transport, session_id, protocol_version, initialized = (
            self._checkpoints[checkpoint_id]
        )
        self._seq = seq
        self._discovered_tools = copy.deepcopy(tools)
        self._resolved_endpoint = endpoint
        self._resolved_transport = transport
        self._session_id = session_id
        self._protocol_version = protocol_version
        self._initialized = initialized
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
        self._session_id = None
        self._protocol_version = None
        self._initialized = False
        self._opened = False
