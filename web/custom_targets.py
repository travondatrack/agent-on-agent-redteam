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
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from fastapi import HTTPException

from app.core.errors import ResourceNotFound
from app.core.local_store import write_json_atomic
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
_HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def _validate_endpoint_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HTTPException(422, "Endpoint URL must be a valid http:// or https:// URL.")
    if parsed.username or parsed.password:
        raise HTTPException(422, "Endpoint URL must not embed credentials.")
    return cleaned


def _validate_env_var(name: str | None) -> str | None:
    if name is None:
        return None
    cleaned = name.strip()
    if not cleaned:
        return None
    if not _ENV_VAR_RE.fullmatch(cleaned):
        raise HTTPException(
            422,
            "Auth env var must be a valid environment variable name (e.g. TARGET_API_KEY).",
        )
    return cleaned


def _validate_header_name(name: str) -> str:
    cleaned = name.strip() or "Authorization"
    if not _HEADER_RE.fullmatch(cleaned):
        raise HTTPException(422, "Auth header name must contain only letters, digits, or '-'.")
    return cleaned


def _resolve_browser_config(
    adapter_kind: str, config: BrowserTargetConfig | None
) -> BrowserTargetConfig | None:
    if adapter_kind != "browser_chat":
        return None
    raw = config or BrowserTargetConfig(profile_preset="streamlit")
    preset = BROWSER_PRESETS.get(raw.profile_preset, {})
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
    return BrowserTargetConfig(
        profile_preset=raw.profile_preset,
        input_selector=input_sel,
        response_selector=response_sel,
        submit_selector=submit_sel,
        new_chat_selector=new_chat_sel,
        settle_timeout_seconds=float(raw.settle_timeout_seconds),
    )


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
        return [CustomTargetRead.model_validate(item) for item in self._read_all()]

    def get(self, target_id: str) -> CustomTargetRead:
        for item in self._read_all():
            if item.get("id") == target_id:
                return CustomTargetRead.model_validate(item)
        raise ResourceNotFound("Custom target was not found.")

    def create(self, payload: CustomTargetCreate) -> CustomTargetRead:
        endpoint_url = _validate_endpoint_url(payload.endpoint_url)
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
            items.append(record.model_dump(mode="json"))
            self._write_all(items)
        return record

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
            updated = CustomTargetRead(
                id=current.id,
                name=name,
                adapter_kind=next_adapter,
                endpoint_url=(
                    _validate_endpoint_url(payload.endpoint_url)
                    if payload.endpoint_url is not None
                    else current.endpoint_url
                ),
                default_model=next_model,
                auth_header_name=(
                    _validate_header_name(payload.auth_header_name)
                    if payload.auth_header_name is not None
                    else current.auth_header_name
                ),
                auth_env_var=(
                    _validate_env_var(payload.auth_env_var)
                    if payload.auth_env_var is not None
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
            items[idx] = updated.model_dump(mode="json")
            self._write_all(items)
        return updated

    def delete(self, target_id: str) -> None:
        with self._lock:
            items = self._read_all()
            remaining = [item for item in items if item.get("id") != target_id]
            if len(remaining) == len(items):
                raise ResourceNotFound("Custom target was not found.")
            self._write_all(remaining)

    def _probe_browser(
        self, target: CustomTargetRead, headers: dict[str, str]
    ) -> CustomTargetProbeResult:
        import ipaddress
        import socket

        from app.db.models import ScopePolicy
        from app.domain.enums import ScopeMode
        from app.scope.guard import ScopeGuard
        from app.targets.browser import BrowserTargetSession
        from app.targets.errors import TargetProtocolError, TargetTimeoutError

        started = time.perf_counter()
        parsed = urlsplit(target.endpoint_url)
        host = parsed.hostname or "127.0.0.1"
        cidrs: list[str] = []
        try:
            addr = ipaddress.ip_address(host)
            cidrs.append(f"{addr}/{addr.max_prefixlen}")
        except ValueError:
            try:
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                infos = socket.getaddrinfo(host, port)
                for info in infos:
                    ip_str = str(info[4][0]).split("%", 1)[0]
                    ip_obj = ipaddress.ip_address(ip_str)
                    cidr = f"{ip_obj}/{ip_obj.max_prefixlen}"
                    if cidr not in cidrs:
                        cidrs.append(cidr)
            except OSError:
                pass
        policy = ScopePolicy(
            name="custom-target-browser-probe",
            mode=ScopeMode.EXPLICIT_ALLOWLIST,
            allowed_hosts=[host],
            allowed_cidrs=cidrs,
            blocked_ports=[],
            allowed_schemes=[parsed.scheme],
        )
        guard = ScopeGuard.from_model(policy)
        browser_cfg = target.browser_config or BrowserTargetConfig(profile_preset="streamlit")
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
                    "persistent_profile_dir": profile_dir,
                }
            },
            runtime_headers=headers,
            interaction_authorized=False,
        )
        try:
            session.open()
            assert session._frame is not None
            session._frame.locator(browser_cfg.input_selector).first.wait_for(
                state="visible", timeout=min(target.timeout_seconds, 12.0) * 1000
            )
            return CustomTargetProbeResult(
                target_id=target.id,
                status="healthy",
                reachable=True,
                http_status=200,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=f"Browser UI ready ({browser_cfg.profile_preset}); chat input located.",
                checked_at=datetime.now(UTC).isoformat(),
            )
        except TargetTimeoutError:
            return CustomTargetProbeResult(
                target_id=target.id,
                status="timeout",
                reachable=False,
                http_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=f"Browser timed out waiting for selector {browser_cfg.input_selector!r}.",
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
                http_status=diag.get("http_status"),
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=str(exc),
                checked_at=datetime.now(UTC).isoformat(),
            )
        except Exception as exc:
            return CustomTargetProbeResult(
                target_id=target.id,
                status="unreachable",
                reachable=False,
                http_status=None,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=f"Browser probe failed: {exc}",
                checked_at=datetime.now(UTC).isoformat(),
            )
        finally:
            session.close()

    async def probe(
        self, target_id: str, session_token: str | None = None
    ) -> CustomTargetProbeResult:
        target = self.get(target_id)
        headers: dict[str, str] = {}
        token = (session_token or "").strip()
        if not token and target.auth_env_var:
            token = (os.environ.get(target.auth_env_var) or "").strip()
        if token:
            value = (
                f"Bearer {token}"
                if target.auth_header_name.lower() == "authorization"
                and not token.lower().startswith("bearer ")
                else token
            )
            headers[target.auth_header_name] = value

        if target.adapter_kind == "browser_chat":
            return await asyncio.to_thread(self._probe_browser, target, headers)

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
                response = await client.get(probe_url, headers=headers)
                if unknown_model and 200 <= response.status_code < 300:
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
