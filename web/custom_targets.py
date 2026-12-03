"""Persistent custom target configuration and lightweight connectivity probing."""

from __future__ import annotations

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
from web.contracts import (
    CustomTargetCreate,
    CustomTargetProbeResult,
    CustomTargetRead,
    CustomTargetUpdate,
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
        now = datetime.now(UTC).isoformat()
        record = CustomTargetRead(
            id=str(uuid4()),
            name=payload.name.strip(),
            adapter_kind=payload.adapter_kind,
            endpoint_url=endpoint_url,
            default_model=payload.default_model.strip(),
            auth_header_name=auth_header_name,
            auth_env_var=auth_env_var,
            timeout_seconds=float(payload.timeout_seconds),
            supports_backtrack=bool(payload.supports_backtrack),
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
            updated = CustomTargetRead(
                id=current.id,
                name=name,
                adapter_kind=payload.adapter_kind or current.adapter_kind,
                endpoint_url=(
                    _validate_endpoint_url(payload.endpoint_url)
                    if payload.endpoint_url is not None
                    else current.endpoint_url
                ),
                default_model=(
                    payload.default_model.strip()
                    if payload.default_model is not None
                    else current.default_model
                ),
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

        probe_url = target.endpoint_url
        if target.adapter_kind == "openai_compatible" and probe_url.rstrip("/").endswith(
            "/chat/completions"
        ):
            probe_url = probe_url.rstrip("/").removesuffix("/chat/completions") + "/models"

        started = time.perf_counter()
        timeout = min(target.timeout_seconds, 10.0)
        try:
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=timeout
            ) as client:
                response = await client.get(probe_url, headers=headers)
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
