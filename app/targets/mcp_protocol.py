"""Standalone standards-based MCP lifecycle, capability, and response helpers.

Supports explicit MCP JSON-RPC 2.0 versions without expanding canonical dispatch
or treating compatibility HTTP exchanges as negotiated MCP sessions.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from app.targets.errors import TargetProtocolError, TargetResponseCorrelationError
from app.targets.protocol_foundation import (
    MCP_SUPPORTED_VERSIONS,
    CancellationToken,
    negotiate_protocol_version,
)


@dataclass(frozen=True, slots=True)
class McpServerCapabilities:
    protocol_version: str
    server_name: str
    server_version: str
    supports_tools: bool
    supports_resources: bool
    supports_prompts: bool
    supports_logging: bool
    transport_kind: Literal["jsonrpc_http", "compatibility_http"] = "jsonrpc_http"
    operational_effects_verified: Literal[False] = False


def build_mcp_initialize_request(
    request_id: int,
    *,
    protocol_version: str = MCP_SUPPORTED_VERSIONS[0],
    client_name: str = "aegis",
    client_version: str = "0.1.0",
) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 MCP initialize request for a supported protocol version."""
    version = negotiate_protocol_version(
        protocol_version,
        MCP_SUPPORTED_VERSIONS,
        protocol_name="MCP",
    )
    if type(request_id) is not int or request_id < 0:
        raise ValueError("MCP JSON-RPC request_id must be a non-negative integer")
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "initialize",
        "params": {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": client_name, "version": client_version},
        },
    }


def build_mcp_initialized_notification() -> dict[str, Any]:
    """Build the standards-based MCP notifications/initialized message (no id)."""
    return {"jsonrpc": "2.0", "method": "notifications/initialized"}


def parse_mcp_initialize_result(
    body: Mapping[str, Any],
    *,
    expected_id: int,
    cancel: CancellationToken | None = None,
) -> McpServerCapabilities:
    """Validate an MCP initialize response and extract server capability metadata."""
    if cancel is not None:
        cancel.raise_if_cancelled()
    if body.get("jsonrpc") != "2.0":
        raise TargetResponseCorrelationError("MCP initialize response must specify jsonrpc '2.0'")
    response_id = body.get("id")
    if type(response_id) is not int or response_id != expected_id:
        raise TargetResponseCorrelationError("MCP initialize response ID mismatch")
    if ("result" in body) == ("error" in body):
        raise TargetResponseCorrelationError("MCP initialize envelope is ambiguous")
    if "error" in body:
        err = body["error"]
        if not isinstance(err, Mapping):
            raise TargetResponseCorrelationError("MCP error must be a JSON object")
        raw_msg = err.get("message")
        msg = raw_msg if isinstance(raw_msg, str) else "MCP initialize error"
        raise TargetProtocolError(msg)

    result = body["result"]
    if not isinstance(result, Mapping):
        raise TargetProtocolError("MCP initialize result must be a JSON object")
    version = negotiate_protocol_version(
        result.get("protocolVersion") if isinstance(result.get("protocolVersion"), str) else None,
        MCP_SUPPORTED_VERSIONS,
        protocol_name="MCP",
    )
    caps = result.get("capabilities")
    if not isinstance(caps, Mapping):
        raise TargetProtocolError("MCP initialize capabilities must be a JSON object")
    info = result.get("serverInfo")
    if (
        not isinstance(info, Mapping)
        or not isinstance(info.get("name"), str)
        or not info["name"].strip()
    ):
        raise TargetProtocolError("MCP initialize serverInfo.name is required")
    server_version = str(info.get("version") or "unknown")
    return McpServerCapabilities(
        protocol_version=version,
        server_name=info["name"].strip(),
        server_version=server_version,
        supports_tools=isinstance(caps.get("tools"), Mapping),
        supports_resources=isinstance(caps.get("resources"), Mapping),
        supports_prompts=isinstance(caps.get("prompts"), Mapping),
        supports_logging=isinstance(caps.get("logging"), Mapping),
    )


def describe_compatibility_http_limits() -> dict[str, Any]:
    """Explicit limitation descriptor for non-JSON-RPC compatibility HTTP MCP mode."""
    return {
        "transport_kind": "compatibility_http",
        "response_binding": "MCP_HTTP_EXCHANGE",
        "supports_version_negotiation": False,
        "supports_lifecycle_handshake": False,
        "supports_streaming_sse": False,
        "canonical_dispatch_eligible": False,
        "operational_effects_verified": False,
    }
