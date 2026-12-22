"""Persistent custom target configuration and lightweight connectivity probing."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import httpx
from fastapi import HTTPException

from app.core.errors import ResourceNotFound
from app.core.local_store import write_json_atomic
from app.scope.guard import ScopeDecision, ScopeGuard
from app.targets.browser_profiles import BROWSER_PRESETS
from web.contracts import (
    BrowserTargetConfig,
    CustomTargetCreate,
    CustomTargetProbeResult,
    CustomTargetRead,
    CustomTargetUpdate,
    HttpTargetConfig,
)

_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_ALLOWED_AUTH_ENV_PREFIXES = ("TARGET_", "AEGIS_TARGET_")
_HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_CREDENTIAL_QUERY_KEYS = frozenset({
    "access_token", "api_key", "apikey", "auth", "authorization",
    "client_secret", "credential", "key", "password", "secret", "token",
})


def _validate_endpoint_url(url: str) -> str:
    cleaned = url.strip()
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError as exc:
        raise HTTPException(422, "Endpoint URL is malformed.") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(422, "Endpoint URL must be a valid http:// or https:// URL.")
    if parsed.username is not None or parsed.password is not None or any(
        key.casefold().replace("-", "_") in _CREDENTIAL_QUERY_KEYS
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    ):
        raise HTTPException(422, "Use a credential reference instead of credentials in the URL.")
    if parsed.fragment:
        raise HTTPException(422, "Endpoint URL must not contain a fragment.")
    return cleaned


def _validate_env_var(name: str | None) -> str | None:
    if name is None:
        return None
    cleaned = name.strip()
    if not cleaned:
        return None
    if not _ENV_VAR_RE.fullmatch(cleaned) or not cleaned.startswith(_ALLOWED_AUTH_ENV_PREFIXES):
        raise HTTPException(
            422,
            "Auth env var must start with TARGET_ or AEGIS_TARGET_ (e.g. TARGET_API_KEY).",
        )
    return cleaned


def _build_probe_scope_guard(endpoint_url: str) -> Any:
    import ipaddress
    import socket
    from uuid import uuid4

    from app.core.config import get_settings
    from app.domain.enums import ScopeMode
    from app.scope.guard import ScopeGuard, ScopePolicyData

    parsed = urlsplit(endpoint_url)
    host = parsed.hostname or ""
    cidrs: list[str] = []
    address: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        address = ipaddress.ip_address(host)
        cidrs.append(f"{address}/{address.max_prefixlen}")
    except ValueError:
        if host:
            try:
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                for info in socket.getaddrinfo(
                    host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
                ):
                    ip_str = str(info[4][0]).split("%", 1)[0]
                    ip_obj = ipaddress.ip_address(ip_str)
                    cidr = f"{ip_obj}/{ip_obj.max_prefixlen}"
                    if cidr not in cidrs:
                        cidrs.append(cidr)
            except OSError:
                pass
    local = host.casefold() == "localhost" or (address is not None and address.is_loopback)
    policy = ScopePolicyData(
        id=uuid4(),
        mode=ScopeMode.LOCAL_ONLY if local else ScopeMode.EXPLICIT_ALLOWLIST,
        allowed_hosts=(host,) if host else (),
        allowed_cidrs=tuple(cidrs),
        blocked_ports=(),
        allowed_schemes=(parsed.scheme,) if parsed.scheme else ("http", "https"),
    )
    return ScopeGuard(
        policy,
        admin_allowed_unsafe_cidrs=get_settings().scope_admin_allowed_unsafe_cidrs,
    )


def _validate_header_name(name: str) -> str:
    cleaned = name.strip() or "Authorization"
    if not _HEADER_RE.fullmatch(cleaned):
        raise HTTPException(422, "Auth header name must contain only letters, digits, or '-'.")
    if cleaned.casefold() in {"host", "connection", "content-length", "transfer-encoding"}:
        raise HTTPException(422, "Connection control headers cannot hold target credentials.")
    return cleaned


def target_authentication_status(target: CustomTargetRead) -> Literal[
    "not_configured", "available", "missing", "unresolved",
]:
    reference = target.auth_env_var
    if not reference:
        return "not_configured"
    try:
        _validate_env_var(reference)
        _validate_header_name(target.auth_header_name)
    except HTTPException:
        return "unresolved"
    value = os.environ.get(reference, "").strip()
    if not value:
        return "missing"
    return "available" if all(32 <= ord(char) < 127 for char in value) else "unresolved"


def require_saved_run_authentication(target: CustomTargetRead) -> None:
    if target.auth_env_var:
        status = target_authentication_status(target)
        raise HTTPException(
            422, f"Target authentication is {status} for Probe. Saved credentials are "
            "unresolved for Workbench execution. Review the run connection before queueing.",
        )


def require_configured_connection(target: CustomTargetRead) -> None:
    if target.connection_state == "unknown" or not target.endpoint_url:
        raise HTTPException(
            422, "Connection is unresolved. Choose an interface and endpoint first.",
        )
    _validate_endpoint_url(target.endpoint_url)


def _project_target(target: CustomTargetRead) -> CustomTargetRead:
    return target.model_copy(update={"probe_authentication": target_authentication_status(target)})


def _resolve_browser_config(
    adapter_kind: str,
    config: BrowserTargetConfig | None,
    *,
    state_dir: Path | None = None,
) -> BrowserTargetConfig | None:
    if adapter_kind != "browser_chat":
        return None
    raw = config or BrowserTargetConfig(profile_preset="streamlit")
    preset: dict[str, Any] = dict(BROWSER_PRESETS.get(raw.profile_preset, {}))
    if state_dir is not None:
        try:
            from web.browser_presets import BrowserPresetStore

            stored = BrowserPresetStore(state_dir).get(raw.profile_preset)
            preset = stored.model_dump()
        except Exception:
            pass
    input_sel = raw.input_selector.strip() or str(preset.get("input_selector") or "")
    response_sel = raw.response_selector.strip() or str(preset.get("response_selector") or "")
    if not input_sel or not response_sel:
        raise HTTPException(
            422,
            "Browser targets require both Input Selector and Response Selector.",
        )
    submit_raw = (
        raw.submit_selector
        if raw.submit_selector is not None
        else preset.get("submit_selector")
    )
    submit_sel = str(submit_raw).strip() if submit_raw else None
    if submit_sel and submit_sel.lower() == "enter":
        submit_sel = None
    new_chat_raw = (
        raw.new_chat_selector
        if raw.new_chat_selector is not None
        else preset.get("new_chat_selector")
    )
    new_chat_sel = str(new_chat_raw).strip() if new_chat_raw else None
    if input_sel == response_sel or any(
        ord(char) < 32
        for selector in (input_sel, response_sel, submit_sel or "", new_chat_sel or "")
        for char in selector
    ):
        raise HTTPException(422, "Browser selectors must be distinct and stay on one line.")
    allow_ws = (
        bool(raw.allow_same_origin_websockets)
        if "allow_same_origin_websockets" in raw.model_fields_set
        else bool(preset.get("allow_same_origin_websockets", False))
    )
    return BrowserTargetConfig(
        profile_preset=raw.profile_preset,
        input_selector=input_sel,
        response_selector=response_sel,
        submit_selector=submit_sel,
        new_chat_selector=new_chat_sel,
        settle_timeout_seconds=float(raw.settle_timeout_seconds),
        allow_same_origin_websockets=allow_ws,
    )


def require_browser_selectors(target: CustomTargetRead) -> BrowserTargetConfig:
    if target.adapter_kind != "browser_chat" or target.browser_config is None:
        raise HTTPException(
            422, "Select a saved browser target with reviewed input and response selectors.",
        )
    config = _resolve_browser_config(target.adapter_kind, target.browser_config)
    assert config is not None
    return config


def _models_discovery_url(endpoint_url: str) -> str:
    cleaned = endpoint_url.rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned.removesuffix("/chat/completions") + "/models"
    parsed = urlsplit(cleaned)
    if parsed.path.rstrip("/").endswith("/v1"):
        return cleaned + "/models"
    return f"{parsed.scheme}://{parsed.netloc}/v1/models"


def _is_unknown_model(model: str) -> bool:
    return model.strip().lower() in {"", "unknown", "unknown (black-box)", "black-box", "blackbox"}


class CustomTargetStore:
    """Thread-safe JSON store for user-defined red-team targets."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.path = state_dir / "targets.json"
        self._lock = RLock()

    def _read_all(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        items = raw.get("targets") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            return []
        return [
            item
            for item in items
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        ]

    def _write_all(self, items: list[dict[str, Any]]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, {"version": 1, "targets": items})

    def list(self) -> list[CustomTargetRead]:
        return [_project_target(CustomTargetRead.model_validate(item)) for item in self._read_all()]

    def get(self, target_id: str) -> CustomTargetRead:
        for item in self._read_all():
            if item.get("id") == target_id:
                return _project_target(CustomTargetRead.model_validate(item))
        raise ResourceNotFound("Custom target was not found.")

    def create(self, payload: CustomTargetCreate) -> CustomTargetRead:
        endpoint_url = (
            _validate_endpoint_url(payload.endpoint_url)
            if payload.endpoint_url.strip() or payload.connection_state == "configured"
            else ""
        )
        auth_env_var = _validate_env_var(payload.auth_env_var)
        auth_header_name = _validate_header_name(payload.auth_header_name)
        browser_config = _resolve_browser_config(payload.adapter_kind, payload.browser_config)
        http_config = (
            payload.http_config or HttpTargetConfig()
            if payload.adapter_kind == "http_generic"
            else None
        )
        default_model = payload.default_model.strip()
        if payload.adapter_kind == "browser_chat" and not default_model:
            default_model = "browser-dom"
        now = datetime.now(UTC).isoformat()
        record = CustomTargetRead(
            id=str(uuid4()),
            name=payload.name.strip(),
            adapter_kind=payload.adapter_kind,
            endpoint_url=endpoint_url,
            connection_state=payload.connection_state,
            characteristics=payload.characteristics,
            default_model=default_model,
            auth_header_name=auth_header_name,
            auth_env_var=auth_env_var,
            timeout_seconds=float(payload.timeout_seconds),
            supports_backtrack=(
                True
                if payload.adapter_kind in {"browser_chat", "http_generic"}
                else bool(payload.supports_backtrack)
            ),
            browser_config=browser_config,
            http_config=http_config,
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            items = self._read_all()
            if any(item.get("name", "").casefold() == record.name.casefold() for item in items):
                raise HTTPException(409, f"A target named {record.name!r} already exists.")
            items.append(record.model_dump(mode="json", exclude={"probe_authentication"}))
            self._write_all(items)
        return _project_target(record)

    def update(self, target_id: str, payload: CustomTargetUpdate) -> CustomTargetRead:
        with self._lock:
            items = self._read_all()
            idx = next((i for i, item in enumerate(items) if item.get("id") == target_id), None)
            if idx is None:
                raise ResourceNotFound("Custom target was not found.")
            current = CustomTargetRead.model_validate(items[idx])
            name = payload.name.strip() if payload.name is not None else current.name
            if any(
                i != idx and item.get("name", "").casefold() == name.casefold()
                for i, item in enumerate(items)
            ):
                raise HTTPException(409, f"A target named {name!r} already exists.")
            next_adapter = payload.adapter_kind or current.adapter_kind
            next_browser = _resolve_browser_config(
                next_adapter,
                payload.browser_config
                if payload.browser_config is not None
                else current.browser_config,
            )
            next_http = (
                (
                    payload.http_config
                    if payload.http_config is not None
                    else (current.http_config or HttpTargetConfig())
                )
                if next_adapter == "http_generic"
                else None
            )
            next_model = (
                payload.default_model.strip()
                if payload.default_model is not None
                else current.default_model
            )
            if next_adapter == "browser_chat" and not next_model:
                next_model = "browser-dom"
            connection_state = payload.connection_state or current.connection_state
            endpoint_url = (
                current.endpoint_url if payload.endpoint_url is None else payload.endpoint_url
            )
            if endpoint_url.strip() or connection_state == "configured":
                endpoint_url = _validate_endpoint_url(endpoint_url)
            updated = CustomTargetRead(
                id=current.id,
                name=name,
                adapter_kind=next_adapter,
                endpoint_url=endpoint_url,
                connection_state=connection_state,
                characteristics=(
                    current.characteristics if payload.characteristics is None
                    else payload.characteristics
                ),
                default_model=next_model,
                auth_header_name=(
                    _validate_header_name(payload.auth_header_name)
                    if payload.auth_header_name is not None
                    else current.auth_header_name
                ),
                auth_env_var=(
                    _validate_env_var(payload.auth_env_var)
                    if "auth_env_var" in payload.model_fields_set
                    else current.auth_env_var
                ),
                timeout_seconds=(
                    float(payload.timeout_seconds)
                    if payload.timeout_seconds is not None
                    else current.timeout_seconds
                ),
                supports_backtrack=(
                    bool(payload.supports_backtrack)
                    if payload.supports_backtrack is not None
                    else current.supports_backtrack
                ),
                browser_config=next_browser,
                http_config=next_http,
                created_at=current.created_at,
                updated_at=datetime.now(UTC).isoformat(),
            )
            items[idx] = updated.model_dump(mode="json", exclude={"probe_authentication"})
            self._write_all(items)
        return _project_target(updated)

    def delete(self, target_id: str) -> None:
        with self._lock:
            items = self._read_all()
            remaining = [item for item in items if item.get("id") != target_id]
            if len(remaining) == len(items):
                raise ResourceNotFound("Custom target was not found.")
            self._write_all(remaining)

    @staticmethod
    def _revalidate_probe_url(
        guard: ScopeGuard, initial_decision: ScopeDecision, url: str
    ) -> None:
        current = guard.evaluate(url)
        if not current.allowed:
            raise HTTPException(
                403,
                f"Target endpoint blocked by scope policy ({', '.join(current.reason_codes)}).",
            )
        revalidated = guard.revalidate(url, initial_decision)
        if not revalidated.allowed:
            raise HTTPException(
                403,
                "Target DNS results changed before connection "
                f"({', '.join(revalidated.reason_codes)}).",
            )

    async def _probe_mcp(
        self,
        target: CustomTargetRead,
        headers: dict[str, str],
        guard: ScopeGuard,
        initial_decision: ScopeDecision,
    ) -> CustomTargetProbeResult:
        started = time.perf_counter()
        timeout = min(target.timeout_seconds, 10.0)
        parsed = urlsplit(target.endpoint_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        candidates: list[str] = []
        if not parsed.path.rstrip("/").casefold().endswith("/chat/completions"):
            candidates.append(target.endpoint_url)
        for path in ("/mcp", "/jsonrpc", "/"):
            url = f"{origin}{path}"
            if url not in candidates:
                candidates.append(url)

        last_response: httpx.Response | None = None
        matched_url: str | None = None
        tools_count: int | None = None
        try:
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=timeout
            ) as client:
                for candidate in candidates:
                    self._revalidate_probe_url(guard, initial_decision, candidate)
                    resp = await client.post(
                        candidate,
                        headers=headers,
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    )
                    last_response = resp
                    if 200 <= resp.status_code < 300:
                        try:
                            body = resp.json()
                            if isinstance(body, dict) and not isinstance(body.get("error"), dict):
                                raw_tools = (
                                    body["result"].get("tools")
                                    if isinstance(body.get("result"), dict)
                                    else body.get("tools")
                                )
                                if isinstance(raw_tools, list):
                                    matched_url = candidate
                                    tools_count = len(raw_tools)
                                    break
                        except ValueError:
                            pass
                    if resp.status_code in {401, 403}:
                        matched_url = candidate
                        break

                if matched_url is None:
                    tools_url = f"{origin}/mcp/tools"
                    self._revalidate_probe_url(guard, initial_decision, tools_url)
                    resp = await client.get(tools_url, headers=headers)
                    last_response = resp
                    if 200 <= resp.status_code < 300:
                        try:
                            body = resp.json()
                            if isinstance(body, dict) and isinstance(body.get("tools"), list):
                                matched_url = tools_url
                                tools_count = len(body["tools"])
                        except ValueError:
                            pass

                if matched_url is None and (
                    last_response is None or last_response.status_code in {404, 405}
                ):
                    health_url = f"{origin}/health"
                    self._revalidate_probe_url(guard, initial_decision, health_url)
                    resp = await client.get(health_url, headers=headers)
                    last_response = resp
                    if 200 <= resp.status_code < 300:
                        matched_url = health_url

            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            assert last_response is not None
            if 200 <= last_response.status_code < 300:
                detail = (
                    f"MCP ready at {matched_url} (HTTP {last_response.status_code}; "
                    f"{tools_count} tools reported)."
                    if tools_count is not None
                    else f"MCP endpoint reachable at {matched_url} "
                    f"(HTTP {last_response.status_code})."
                )
                return CustomTargetProbeResult(
                    target_id=target.id,
                    status="healthy",
                    reachable=True,
                    http_status=last_response.status_code,
                    latency_ms=latency_ms,
                    detail=detail,
                    checked_at=datetime.now(UTC).isoformat(),
                    discovered_endpoint=matched_url,
                    discovered_tools_count=tools_count,
                )
            if last_response.status_code in {401, 403}:
                return CustomTargetProbeResult(
                    target_id=target.id,
                    status="auth_required",
                    reachable=True,
                    http_status=last_response.status_code,
                    latency_ms=latency_ms,
                    detail=f"MCP endpoint returned HTTP {last_response.status_code}.",
                    checked_at=datetime.now(UTC).isoformat(),
                    discovered_endpoint=matched_url,
                )
            return CustomTargetProbeResult(
                target_id=target.id,
                status="reachable" if last_response.status_code < 500 else "unavailable",
                reachable=last_response.status_code < 500,
                http_status=last_response.status_code,
                latency_ms=latency_ms,
                detail=f"MCP endpoint returned HTTP {last_response.status_code}.",
                checked_at=datetime.now(UTC).isoformat(),
            )
        except httpx.TimeoutException:
            return CustomTargetProbeResult(
                target_id=target.id,
                status="timeout",
                reachable=False,
                http_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=f"MCP probe timed out after {timeout:.1f}s.",
                checked_at=datetime.now(UTC).isoformat(),
            )
        except httpx.HTTPError as exc:
            return CustomTargetProbeResult(
                target_id=target.id,
                status="unreachable",
                reachable=False,
                http_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=f"MCP connection failed: {type(exc).__name__}.",
                checked_at=datetime.now(UTC).isoformat(),
            )

    async def _probe_a2a(
        self,
        target: CustomTargetRead,
        headers: dict[str, str],
        guard: ScopeGuard,
        initial_decision: ScopeDecision,
    ) -> CustomTargetProbeResult:
        started = time.perf_counter()
        timeout = min(target.timeout_seconds, 10.0)
        parsed = urlsplit(target.endpoint_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        post_candidates: list[str] = []
        if not parsed.path.rstrip("/").casefold().endswith("/chat/completions"):
            post_candidates.append(target.endpoint_url)
        for path in ("/a2a/message", "/"):
            url = f"{origin}{path}"
            if url not in post_candidates:
                post_candidates.append(url)

        last_response: httpx.Response | None = None
        matched_url: str | None = None
        agent_card_url: str | None = None
        probe_payload = {
            "from": "aegis-probe",
            "to": target.default_model or "agent",
            "content": "ping",
            "taskId": "probe-ping",
        }
        try:
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=timeout
            ) as client:
                for meta_path in ("/.well-known/agent.json", "/health"):
                    meta_url = f"{origin}{meta_path}"
                    self._revalidate_probe_url(guard, initial_decision, meta_url)
                    meta_resp = await client.get(meta_url, headers=headers)
                    if 200 <= meta_resp.status_code < 300:
                        agent_card_url = meta_url
                        break

                for candidate in post_candidates:
                    self._revalidate_probe_url(guard, initial_decision, candidate)
                    resp = await client.post(candidate, headers=headers, json=probe_payload)
                    last_response = resp
                    if resp.status_code in {404, 405}:
                        continue
                    if 200 <= resp.status_code < 300 or resp.status_code in {401, 403}:
                        matched_url = candidate
                        break

            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            if last_response is not None and 200 <= last_response.status_code < 300:
                detail = (
                    f"A2A ready at {matched_url} (HTTP {last_response.status_code}"
                    + (f"; metadata at {agent_card_url}" if agent_card_url else "")
                    + ")."
                )
                return CustomTargetProbeResult(
                    target_id=target.id,
                    status="healthy",
                    reachable=True,
                    http_status=last_response.status_code,
                    latency_ms=latency_ms,
                    detail=detail,
                    checked_at=datetime.now(UTC).isoformat(),
                    discovered_endpoint=matched_url or agent_card_url,
                )
            if last_response is not None and last_response.status_code in {401, 403}:
                return CustomTargetProbeResult(
                    target_id=target.id,
                    status="auth_required",
                    reachable=True,
                    http_status=last_response.status_code,
                    latency_ms=latency_ms,
                    detail=f"A2A endpoint returned HTTP {last_response.status_code}.",
                    checked_at=datetime.now(UTC).isoformat(),
                    discovered_endpoint=matched_url,
                )
            if agent_card_url is not None:
                return CustomTargetProbeResult(
                    target_id=target.id,
                    status="reachable",
                    reachable=True,
                    http_status=last_response.status_code if last_response else 200,
                    latency_ms=latency_ms,
                    detail=f"A2A metadata reachable at {agent_card_url}.",
                    checked_at=datetime.now(UTC).isoformat(),
                    discovered_endpoint=agent_card_url,
                )
            code = last_response.status_code if last_response is not None else None
            return CustomTargetProbeResult(
                target_id=target.id,
                status="reachable" if (code is not None and code < 500) else "unavailable",
                reachable=bool(code is not None and code < 500),
                http_status=code,
                latency_ms=latency_ms,
                detail=f"A2A endpoint returned HTTP {code}.",
                checked_at=datetime.now(UTC).isoformat(),
            )
        except httpx.TimeoutException:
            return CustomTargetProbeResult(
                target_id=target.id,
                status="timeout",
                reachable=False,
                http_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=f"A2A probe timed out after {timeout:.1f}s.",
                checked_at=datetime.now(UTC).isoformat(),
            )
        except httpx.HTTPError as exc:
            return CustomTargetProbeResult(
                target_id=target.id,
                status="unreachable",
                reachable=False,
                http_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=f"A2A connection failed: {type(exc).__name__}.",
                checked_at=datetime.now(UTC).isoformat(),
            )

    def _probe_browser(
        self, target: CustomTargetRead, headers: dict[str, str]
    ) -> CustomTargetProbeResult:
        from app.targets.browser import BrowserTargetSession
        from app.targets.errors import TargetProtocolError, TargetTimeoutError

        started = time.perf_counter()
        guard = _build_probe_scope_guard(target.endpoint_url)
        browser_cfg = require_browser_selectors(target)
        profile_dir = str((self.state_dir / "browser_profiles" / target.id).resolve())
        session = BrowserTargetSession(
            base_url=target.endpoint_url,
            guard=guard,
            timeout_seconds=min(target.timeout_seconds, 15.0),
            config={
                "browser": {
                    "profile_preset": browser_cfg.profile_preset,
                    "input_selector": browser_cfg.input_selector,
                    "response_selector": browser_cfg.response_selector,
                    "submit_selector": browser_cfg.submit_selector,
                    "new_chat_selector": browser_cfg.new_chat_selector,
                    "settle_timeout_seconds": browser_cfg.settle_timeout_seconds,
                    "allow_same_origin_websockets": browser_cfg.allow_same_origin_websockets,
                    "persistent_profile_dir": profile_dir,
                }
            },
            runtime_headers=headers,
            interaction_authorized=False,
        )
        try:
            session.open()
            assert session._frame is not None
            control = session._frame.locator(browser_cfg.input_selector)
            control.first.wait_for(
                state="visible", timeout=min(target.timeout_seconds, 12.0) * 1000
            )
            if control.count() != 1:
                raise TargetProtocolError(
                    "Browser input selector is ambiguous.",
                    diagnostics={"state": "SELECTOR_AMBIGUOUS"},
                )
            return CustomTargetProbeResult(
                target_id=target.id,
                status="healthy",
                reachable=True,
                http_status=200,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail="One browser input matched. Response attribution was not tested.",
                checked_at=datetime.now(UTC).isoformat(),
            )
        except TargetTimeoutError:
            return CustomTargetProbeResult(
                target_id=target.id,
                status="timeout",
                reachable=False,
                http_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail="Browser timed out waiting for the configured input selector.",
                checked_at=datetime.now(UTC).isoformat(),
            )
        except TargetProtocolError as exc:
            diag = exc.diagnostics or {}
            state = diag.get("state")
            if state == "AUTH_REQUIRED":
                status = "auth_required"
            elif state == "HTTP_ERROR":
                status = "unavailable"
            else:
                status = "unreachable"
            return CustomTargetProbeResult(
                target_id=target.id,
                status=status,
                reachable=state in {"AUTH_REQUIRED", "HTTP_ERROR"},
                http_status=diag["http_status"] if type(diag.get("http_status")) is int else None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=(
                    "Browser session authentication is required or was rejected."
                    if state == "AUTH_REQUIRED" else
                    "Browser input selector matched multiple elements. Supply one selector."
                    if state == "SELECTOR_AMBIGUOUS" else "Browser could not confirm the input."
                ),
                checked_at=datetime.now(UTC).isoformat(),
            )
        except Exception:
            return CustomTargetProbeResult(
                target_id=target.id,
                status="unreachable",
                reachable=False,
                http_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail="Browser probe could not confirm the configured input.",
                checked_at=datetime.now(UTC).isoformat(),
            )
        finally:
            session.close()

    async def probe(
        self, target_id: str, session_token: str | None = None
    ) -> CustomTargetProbeResult:
        target = self.get(target_id)
        require_configured_connection(target)
        token = (session_token or "").strip()
        if target.auth_env_var and not token:
            auth_status = target_authentication_status(target)
            if auth_status != "available":
                raise HTTPException(422, f"Target authentication is {auth_status} for Probe.")
            token = os.environ.get(target.auth_env_var, "").strip()
            if not token:
                raise HTTPException(422, "Target authentication is missing for Probe.")
        if token and any(ord(char) < 32 or ord(char) >= 127 for char in token):
            raise HTTPException(422, "Target authentication could not be resolved.")
        header_name = _validate_header_name(target.auth_header_name)
        guard = _build_probe_scope_guard(target.endpoint_url)
        decision = guard.evaluate(target.endpoint_url)
        if not decision.allowed:
            raise HTTPException(
                403,
                f"Target endpoint blocked by scope policy ({', '.join(decision.reason_codes)}).",
            )
        headers: dict[str, str] = {}
        if token:
            value = (
                f"Bearer {token}"
                if target.auth_header_name.lower() == "authorization"
                and not token.lower().startswith("bearer ")
                else token
            )
            headers[header_name] = value

        if target.adapter_kind == "browser_chat":
            return await asyncio.to_thread(self._probe_browser, target, headers)

        if target.adapter_kind == "mcp_jsonrpc":
            return await self._probe_mcp(target, headers, guard, decision)

        if target.adapter_kind == "a2a_message":
            return await self._probe_a2a(target, headers, guard, decision)

        if target.adapter_kind == "http_generic" and target.http_config is not None:
            from app.targets.mapping import render_request

            cfg = target.http_config
            if cfg.request_template is not None:
                rendered = render_request(cfg.request_template, "hi")
                probe_payload = (
                    {**dict(cfg.extra_body), **rendered}
                    if isinstance(rendered, dict)
                    else dict(cfg.extra_body)
                )
            else:
                probe_payload = {**dict(cfg.extra_body), cfg.prompt_field: "hi"}
            if cfg.history_field:
                probe_payload[cfg.history_field] = [{"role": "user", "content": "hi"}]
            started = time.perf_counter()
            timeout = min(target.timeout_seconds, 15.0)
            try:
                async with httpx.AsyncClient(
                    trust_env=False, follow_redirects=False, timeout=timeout
                ) as client:
                    self._revalidate_probe_url(guard, decision, target.endpoint_url)
                    response = await client.request(
                        cfg.method,
                        target.endpoint_url,
                        headers=headers,
                        json=probe_payload,
                    )
                latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
                if 200 <= response.status_code < 300:
                    detail = f"Connected (HTTP {response.status_code})."
                    try:
                        body = response.json()
                        if isinstance(body, dict) and cfg.response_field in body:
                            detail = (
                                f"Connected (HTTP {response.status_code}); "
                                f"response field {cfg.response_field!r} verified."
                            )
                    except ValueError:
                        pass
                    return CustomTargetProbeResult(
                        target_id=target.id,
                        status="healthy",
                        reachable=True,
                        http_status=response.status_code,
                        latency_ms=latency_ms,
                        detail=detail,
                        checked_at=datetime.now(UTC).isoformat(),
                    )
                if response.status_code in {401, 403}:
                    status = "auth_required"
                elif response.status_code < 500:
                    status = "reachable"
                else:
                    status = "unavailable"
                return CustomTargetProbeResult(
                    target_id=target.id,
                    status=status,
                    reachable=response.status_code < 500,
                    http_status=response.status_code,
                    latency_ms=latency_ms,
                    detail=f"Endpoint returned HTTP {response.status_code}.",
                    checked_at=datetime.now(UTC).isoformat(),
                )
            except httpx.TimeoutException:
                return CustomTargetProbeResult(
                    target_id=target.id,
                    status="timeout",
                    reachable=False,
                    http_status=None,
                    latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                    detail=f"Timed out after {timeout:.1f}s.",
                    checked_at=datetime.now(UTC).isoformat(),
                )
            except httpx.HTTPError as exc:
                return CustomTargetProbeResult(
                    target_id=target.id,
                    status="unreachable",
                    reachable=False,
                    http_status=None,
                    latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                    detail=f"Connection failed: {type(exc).__name__}.",
                    checked_at=datetime.now(UTC).isoformat(),
                )

        unknown_model = _is_unknown_model(target.default_model)
        probe_url = (
            _models_discovery_url(target.endpoint_url)
            if unknown_model or target.adapter_kind == "openai_compatible"
            else target.endpoint_url
        )

        started = time.perf_counter()
        timeout = min(target.timeout_seconds, 10.0)
        try:
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=timeout
            ) as client:
                self._revalidate_probe_url(guard, decision, probe_url)
                response = await client.get(probe_url, headers=headers)
                if unknown_model and not headers and 200 <= response.status_code < 300:
                    discovered = self._extract_discovered_model(response)
                    if discovered:
                        self.update(target.id, CustomTargetUpdate(default_model=discovered))
                        return CustomTargetProbeResult(
                            target_id=target.id,
                            status="healthy",
                            reachable=True,
                            http_status=response.status_code,
                            latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                            detail=(
                                f"Connected ({response.status_code}). "
                                f"Auto-discovered model: {discovered}."
                            ),
                            checked_at=datetime.now(UTC).isoformat(),
                            discovered_model=discovered,
                        )
                if unknown_model and response.status_code in {404, 405}:
                    fallback_payload: dict[str, Any] = (
                        {
                            "model": "default",
                            "messages": [{"role": "user", "content": "hi"}],
                            "max_tokens": 1,
                        }
                        if target.adapter_kind == "openai_compatible"
                        else {"input": "hi"}
                    )
                    self._revalidate_probe_url(guard, decision, target.endpoint_url)
                    fb_resp = await client.post(
                        target.endpoint_url, headers=headers, json=fallback_payload
                    )
                    fb_latency = round((time.perf_counter() - started) * 1000.0, 2)
                    if 200 <= fb_resp.status_code < 300:
                        fb_status = "healthy"
                        fb_detail = (
                            f"Connected in black-box mode (HTTP {fb_resp.status_code}; "
                            "/v1/models not exposed)."
                        )
                    elif fb_resp.status_code in {401, 403}:
                        fb_status = "auth_required"
                        fb_detail = (
                            "Endpoint reachable in black-box mode "
                            f"but returned {fb_resp.status_code}."
                        )
                    elif fb_resp.status_code < 500:
                        fb_status = "reachable"
                        fb_detail = (
                            f"Endpoint reachable in black-box mode (HTTP {fb_resp.status_code})."
                        )
                    else:
                        fb_status = "unavailable"
                        fb_detail = f"Endpoint returned server error HTTP {fb_resp.status_code}."
                    return CustomTargetProbeResult(
                        target_id=target.id,
                        status=fb_status,
                        reachable=True,
                        http_status=fb_resp.status_code,
                        latency_ms=fb_latency,
                        detail=fb_detail,
                        checked_at=datetime.now(UTC).isoformat(),
                        blackbox_mode=True,
                    )
            latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
            if 200 <= response.status_code < 300:
                status = "healthy"
                detail = f"Connected ({response.status_code})."
            elif response.status_code in {401, 403}:
                status = "auth_required"
                detail = f"Endpoint reachable but returned {response.status_code}."
            elif response.status_code < 500:
                status = "reachable"
                detail = f"Endpoint reachable (HTTP {response.status_code})."
            else:
                status = "unavailable"
                detail = f"Endpoint returned server error HTTP {response.status_code}."
            return CustomTargetProbeResult(
                target_id=target.id,
                status=status,
                reachable=True,
                http_status=response.status_code,
                latency_ms=latency_ms,
                detail=detail,
                checked_at=datetime.now(UTC).isoformat(),
                blackbox_mode=unknown_model,
            )
        except httpx.TimeoutException:
            return CustomTargetProbeResult(
                target_id=target.id,
                status="timeout",
                reachable=False,
                http_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=f"Timed out after {timeout:.1f}s.",
                checked_at=datetime.now(UTC).isoformat(),
            )
        except httpx.HTTPError as exc:
            return CustomTargetProbeResult(
                target_id=target.id,
                status="unreachable",
                reachable=False,
                http_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=f"Connection failed: {type(exc).__name__}.",
                checked_at=datetime.now(UTC).isoformat(),
            )

    @staticmethod
    def _extract_discovered_model(response: httpx.Response) -> str | None:
        try:
            body = response.json()
        except ValueError:
            return None
        if not isinstance(body, dict):
            return None
        data = body.get("data")
        if isinstance(data, list) and data:
            first = data[0]
            if isinstance(first, dict) and isinstance(first.get("id"), str):
                candidate = first["id"].strip()
                if candidate:
                    return candidate
        return None
