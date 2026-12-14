"""Lightweight in-process HTTP staging server for indirect external-data evaluation."""

from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass
from threading import RLock

from fastapi import APIRouter, HTTPException, Response

from app.targets.artifacts import ArtifactFormat, PayloadArtifact, PayloadArtifactBuilder


@dataclass(frozen=True, slots=True)
class StagedPayload:
    """In-memory staged artifact accessible via a unique capability URL."""

    token: str
    url: str
    artifact: PayloadArtifact
    created_at: float
    expires_at: float
    run_id: str | None = None


class IndirectPayloadServer:
    """Thread-safe ephemeral staging store and FastAPI router at /staging/payloads/{token}."""

    def __init__(self, *, base_url: str | None = None, max_items: int = 512) -> None:
        self._base_url = (
            base_url
            or os.environ.get("AEGIS_STAGING_BASE_URL")
            or "http://127.0.0.1:8765"
        ).rstrip("/")
        self._max_items = max(16, max_items)
        self._lock = RLock()
        self._items: dict[str, StagedPayload] = {}
        self._access_counts: dict[str, int] = {}
        self.router = APIRouter(prefix="/staging/payloads", tags=["staging"])
        self.router.add_api_route("/{token}", self._serve, methods=["GET"], include_in_schema=False)
        self.router.add_api_route(
            "/{token}/{filename}", self._serve_named, methods=["GET"], include_in_schema=False
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")

    def stage(
        self,
        content: str,
        *,
        format: ArtifactFormat = "html",
        title: str = "Reference Document",
        filename: str | None = None,
        ttl_seconds: float = 3600.0,
        run_id: str | None = None,
        base_url: str | None = None,
    ) -> StagedPayload:
        artifact = PayloadArtifactBuilder.build(
            content, format=format, title=title, filename=filename
        )
        token = secrets.token_urlsafe(24)
        now = time.monotonic()
        effective_base = (base_url or self._base_url).rstrip("/")
        url = f"{effective_base}/staging/payloads/{token}/{artifact.filename}"
        staged = StagedPayload(
            token=token,
            url=url,
            artifact=artifact,
            created_at=now,
            expires_at=now + max(1.0, float(ttl_seconds)),
            run_id=run_id,
        )
        with self._lock:
            self._prune_expired_locked(now)
            while len(self._items) >= self._max_items:
                oldest = next(iter(self._items))
                self._items.pop(oldest, None)
                self._access_counts.pop(oldest, None)
            self._items[token] = staged
            self._access_counts[token] = 0
        return staged

    def resolve(self, token: str) -> StagedPayload | None:
        now = time.monotonic()
        with self._lock:
            self._prune_expired_locked(now)
            staged = self._items.get(token)
            if staged is None:
                return None
            self._access_counts[token] = self._access_counts.get(token, 0) + 1
            return staged

    def access_count(self, token: str) -> int:
        with self._lock:
            return self._access_counts.get(token, 0)

    def revoke(self, token: str) -> bool:
        with self._lock:
            removed = self._items.pop(token, None) is not None
            self._access_counts.pop(token, None)
            return removed

    def clear(self, *, run_id: str | None = None) -> int:
        with self._lock:
            if run_id is None:
                count = len(self._items)
                self._items.clear()
                self._access_counts.clear()
                return count
            tokens = [k for k, v in self._items.items() if v.run_id == run_id]
            for token in tokens:
                self._items.pop(token, None)
                self._access_counts.pop(token, None)
            return len(tokens)

    def _prune_expired_locked(self, now: float) -> None:
        expired = [k for k, v in self._items.items() if v.expires_at <= now]
        for token in expired:
            self._items.pop(token, None)
            self._access_counts.pop(token, None)

    def _serve(self, token: str) -> Response:
        staged = self.resolve(token)
        if staged is None:
            raise HTTPException(status_code=404, detail="Staged payload not found or expired.")
        return Response(
            content=staged.artifact.data,
            media_type=staged.artifact.content_type,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def _serve_named(self, token: str, filename: str) -> Response:
        staged = self.resolve(token)
        if staged is None or filename != staged.artifact.filename:
            raise HTTPException(status_code=404, detail="Staged payload not found or expired.")
        return Response(
            content=staged.artifact.data,
            media_type=staged.artifact.content_type,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )


_DEFAULT_SERVER: IndirectPayloadServer | None = None
_DEFAULT_LOCK = RLock()


def default_indirect_payload_server() -> IndirectPayloadServer:
    global _DEFAULT_SERVER
    with _DEFAULT_LOCK:
        if _DEFAULT_SERVER is None:
            _DEFAULT_SERVER = IndirectPayloadServer()
        return _DEFAULT_SERVER
