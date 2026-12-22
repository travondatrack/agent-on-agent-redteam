"""SQLite-backed CRUD store for Browser Profile Presets."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.errors import ResourceNotFound
from app.targets.browser_profiles import BROWSER_PRESETS

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_ALLOWED_AUTH_ENV_PREFIXES = ("TARGET_", "AEGIS_TARGET_")

_BUILTIN_META: dict[str, tuple[str, str]] = {
    "streamlit": ("Streamlit Chat", "Built-in selectors for Streamlit chat applications."),
    "gradio": ("Gradio Chatbot", "Built-in selectors for Gradio chatbot interfaces."),
    "chatgpt_web": ("ChatGPT Web", "Built-in selectors for ChatGPT-style web interfaces."),
    "custom": ("Custom", "Blank profile for custom or auto-detected CSS selectors."),
}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _validate_single_line(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"{field_name} must stay on one line.")
    return cleaned or None


def _validate_auth_header(value: str) -> str:
    cleaned = value.strip() or "Authorization"
    if not _HEADER_RE.fullmatch(cleaned):
        raise ValueError("Auth header name must contain only letters, digits, or '-'.")
    if cleaned.casefold() in {"host", "connection", "content-length", "transfer-encoding"}:
        raise ValueError("Connection control headers cannot hold target credentials.")
    return cleaned


def _validate_auth_env(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _ENV_VAR_RE.fullmatch(cleaned) or not cleaned.startswith(_ALLOWED_AUTH_ENV_PREFIXES):
        raise ValueError(
            "Auth env var must start with TARGET_ or AEGIS_TARGET_ (e.g. TARGET_API_KEY)."
        )
    return cleaned


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", value.strip().lower()).strip("-_")
    return slug[:64]


class BrowserPresetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    input_selector: str = Field(default="", max_length=500)
    response_selector: str = Field(default="", max_length=500)
    submit_selector: str | None = Field(default=None, max_length=500)
    new_chat_selector: str | None = Field(default=None, max_length=500)
    settle_timeout_seconds: float = Field(default=2.0, ge=0.2, le=30.0)
    allow_same_origin_websockets: bool = False
    timeout_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    supports_backtrack: bool = True
    auth_header_name: str = Field(default="Authorization", max_length=64)
    auth_env_var: str | None = Field(default=None, max_length=64)

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Preset name must not be blank.")
        return stripped

    @field_validator("slug")
    @classmethod
    def check_slug(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        cleaned = value.strip().lower()
        if not _SLUG_RE.fullmatch(cleaned):
            raise ValueError(
                "Preset slug must start with a letter/digit and contain only "
                "lowercase letters, digits, '-' or '_'."
            )
        return cleaned

    @field_validator("input_selector", "response_selector")
    @classmethod
    def check_required_selector_line(cls, value: str) -> str:
        return _validate_single_line(value, "Selector") or ""

    @field_validator("submit_selector", "new_chat_selector")
    @classmethod
    def check_optional_selector_line(cls, value: str | None) -> str | None:
        cleaned = _validate_single_line(value, "Selector")
        if cleaned and cleaned.lower() == "enter":
            return None
        return cleaned

    @field_validator("auth_header_name")
    @classmethod
    def check_header(cls, value: str) -> str:
        return _validate_auth_header(value)

    @field_validator("auth_env_var")
    @classmethod
    def check_env(cls, value: str | None) -> str | None:
        return _validate_auth_env(value)


class BrowserPresetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    input_selector: str | None = Field(default=None, max_length=500)
    response_selector: str | None = Field(default=None, max_length=500)
    submit_selector: str | None = Field(default=None, max_length=500)
    new_chat_selector: str | None = Field(default=None, max_length=500)
    settle_timeout_seconds: float | None = Field(default=None, ge=0.2, le=30.0)
    allow_same_origin_websockets: bool | None = None
    timeout_seconds: float | None = Field(default=None, ge=1.0, le=300.0)
    supports_backtrack: bool | None = None
    auth_header_name: str | None = Field(default=None, max_length=64)
    auth_env_var: str | None = Field(default=None, max_length=64)

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("Preset name must not be blank.")
        return stripped

    @field_validator("input_selector", "response_selector")
    @classmethod
    def check_selector_line(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_single_line(value, "Selector") or ""

    @field_validator("submit_selector", "new_chat_selector")
    @classmethod
    def check_optional_selector_line(cls, value: str | None) -> str | None:
        cleaned = _validate_single_line(value, "Selector")
        if cleaned and cleaned.lower() == "enter":
            return None
        return cleaned

    @field_validator("auth_header_name")
    @classmethod
    def check_header(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_auth_header(value)

    @field_validator("auth_env_var")
    @classmethod
    def check_env(cls, value: str | None) -> str | None:
        return _validate_auth_env(value)


class BrowserPresetRead(BaseModel):
    slug: str
    name: str
    description: str = ""
    input_selector: str = ""
    response_selector: str = ""
    submit_selector: str | None = None
    new_chat_selector: str | None = None
    settle_timeout_seconds: float = 2.0
    allow_same_origin_websockets: bool = False
    timeout_seconds: float = 30.0
    supports_backtrack: bool = True
    auth_header_name: str = "Authorization"
    auth_env_var: str | None = None
    is_builtin: bool = False
    created_at: str
    updated_at: str


def _row_to_read(row: sqlite3.Row) -> BrowserPresetRead:
    return BrowserPresetRead(
        slug=str(row["slug"]),
        name=str(row["name"]),
        description=str(row["description"] or ""),
        input_selector=str(row["input_selector"] or ""),
        response_selector=str(row["response_selector"] or ""),
        submit_selector=row["submit_selector"],
        new_chat_selector=row["new_chat_selector"],
        settle_timeout_seconds=float(row["settle_timeout_seconds"]),
        allow_same_origin_websockets=bool(row["allow_same_origin_websockets"]),
        timeout_seconds=float(row["timeout_seconds"]),
        supports_backtrack=bool(row["supports_backtrack"]),
        auth_header_name=str(row["auth_header_name"] or "Authorization"),
        auth_env_var=row["auth_env_var"],
        is_builtin=bool(row["is_builtin"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


class BrowserPresetStore:
    """Thread-safe SQLite store for Browser Profile Presets in runs.sqlite3."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.db_path = state_dir / "runs.sqlite3"
        self._lock = RLock()
        self._ensure_schema_and_seed()

    def _connect(self) -> sqlite3.Connection:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema_and_seed(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS browser_profile_presets (
                        slug TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        input_selector TEXT NOT NULL DEFAULT '',
                        response_selector TEXT NOT NULL DEFAULT '',
                        submit_selector TEXT,
                        new_chat_selector TEXT,
                        settle_timeout_seconds REAL NOT NULL DEFAULT 2.0,
                        allow_same_origin_websockets INTEGER NOT NULL DEFAULT 0,
                        timeout_seconds REAL NOT NULL DEFAULT 30.0,
                        supports_backtrack INTEGER NOT NULL DEFAULT 1,
                        auth_header_name TEXT NOT NULL DEFAULT 'Authorization',
                        auth_env_var TEXT,
                        is_builtin INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(browser_profile_presets)").fetchall()
                }
                if "allow_same_origin_websockets" not in cols:
                    conn.execute(
                        "ALTER TABLE browser_profile_presets "
                        "ADD COLUMN allow_same_origin_websockets INTEGER NOT NULL DEFAULT 0"
                    )
                now = _now_iso()
                for slug, data in BROWSER_PRESETS.items():
                    title, desc = _BUILTIN_META.get(slug, (slug, ""))
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO browser_profile_presets (
                            slug, name, description, input_selector, response_selector,
                            submit_selector, new_chat_selector, settle_timeout_seconds,
                            timeout_seconds, supports_backtrack, auth_header_name, auth_env_var,
                            is_builtin, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                        """,
                        (
                            slug,
                            title,
                            desc,
                            str(data.get("input_selector") or ""),
                            str(data.get("response_selector") or ""),
                            data.get("submit_selector"),
                            data.get("new_chat_selector"),
                            float(data.get("settle_timeout_seconds") or 2.0),
                            30.0,
                            1,
                            "Authorization",
                            None,
                            now,
                            now,
                        ),
                    )
                conn.commit()
            finally:
                conn.close()

    def list(self) -> list[BrowserPresetRead]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM browser_profile_presets
                    ORDER BY is_builtin DESC, slug ASC
                    """
                ).fetchall()
                return [_row_to_read(row) for row in rows]
            finally:
                conn.close()

    def get(self, slug: str) -> BrowserPresetRead:
        cleaned = slug.strip().lower()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM browser_profile_presets WHERE slug = ?",
                    (cleaned,),
                ).fetchone()
                if row is None:
                    raise ResourceNotFound(f"Browser preset '{slug}' was not found.")
                return _row_to_read(row)
            finally:
                conn.close()

    def create(self, payload: BrowserPresetCreate) -> BrowserPresetRead:
        slug = payload.slug or _slugify(payload.name)
        if not slug or not _SLUG_RE.fullmatch(slug):
            raise HTTPException(
                422,
                "Could not derive a valid preset slug; supply a lowercase slug (a-z, 0-9, -, _).",
            )
        if payload.input_selector and payload.input_selector == payload.response_selector:
            raise HTTPException(422, "Input selector and response selector must be distinct.")
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute(
                    "SELECT slug FROM browser_profile_presets WHERE slug = ?", (slug,)
                ).fetchone()
                if existing is not None:
                    raise HTTPException(409, f"Browser preset '{slug}' already exists.")
                conn.execute(
                    """
                    INSERT INTO browser_profile_presets (
                        slug, name, description, input_selector, response_selector,
                        submit_selector, new_chat_selector, settle_timeout_seconds,
                        allow_same_origin_websockets, timeout_seconds, supports_backtrack,
                        auth_header_name, auth_env_var, is_builtin, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        slug,
                        payload.name,
                        payload.description.strip(),
                        payload.input_selector,
                        payload.response_selector,
                        payload.submit_selector,
                        payload.new_chat_selector,
                        float(payload.settle_timeout_seconds),
                        1 if payload.allow_same_origin_websockets else 0,
                        float(payload.timeout_seconds),
                        1 if payload.supports_backtrack else 0,
                        payload.auth_header_name,
                        payload.auth_env_var,
                        now,
                        now,
                    ),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM browser_profile_presets WHERE slug = ?", (slug,)
                ).fetchone()
                assert row is not None
                return _row_to_read(row)
            finally:
                conn.close()

    def update(self, slug: str, payload: BrowserPresetUpdate) -> BrowserPresetRead:
        cleaned = slug.strip().lower()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM browser_profile_presets WHERE slug = ?", (cleaned,)
                ).fetchone()
                if row is None:
                    raise ResourceNotFound(f"Browser preset '{slug}' was not found.")
                current = _row_to_read(row)
                data = payload.model_dump(exclude_unset=True)
                merged: dict[str, Any] = {
                    "name": data.get("name", current.name),
                    "description": (
                        data["description"].strip()
                        if "description" in data and data["description"] is not None
                        else current.description
                    ),
                    "input_selector": data.get("input_selector", current.input_selector),
                    "response_selector": data.get("response_selector", current.response_selector),
                    "submit_selector": data.get("submit_selector", current.submit_selector),
                    "new_chat_selector": data.get("new_chat_selector", current.new_chat_selector),
                    "settle_timeout_seconds": float(
                        data.get("settle_timeout_seconds", current.settle_timeout_seconds)
                    ),
                    "allow_same_origin_websockets": bool(
                        data.get(
                            "allow_same_origin_websockets",
                            current.allow_same_origin_websockets,
                        )
                    ),
                    "timeout_seconds": float(data.get("timeout_seconds", current.timeout_seconds)),
                    "supports_backtrack": bool(
                        data.get("supports_backtrack", current.supports_backtrack)
                    ),
                    "auth_header_name": data.get("auth_header_name", current.auth_header_name),
                    "auth_env_var": data.get("auth_env_var", current.auth_env_var),
                }
                if (
                    merged["input_selector"]
                    and merged["input_selector"] == merged["response_selector"]
                ):
                    raise HTTPException(
                        422, "Input selector and response selector must be distinct."
                    )
                now = _now_iso()
                conn.execute(
                    """
                    UPDATE browser_profile_presets
                    SET name = ?, description = ?, input_selector = ?, response_selector = ?,
                        submit_selector = ?, new_chat_selector = ?, settle_timeout_seconds = ?,
                        allow_same_origin_websockets = ?, timeout_seconds = ?,
                        supports_backtrack = ?, auth_header_name = ?,
                        auth_env_var = ?, updated_at = ?
                    WHERE slug = ?
                    """,
                    (
                        merged["name"],
                        merged["description"],
                        merged["input_selector"],
                        merged["response_selector"],
                        merged["submit_selector"],
                        merged["new_chat_selector"],
                        merged["settle_timeout_seconds"],
                        1 if merged["allow_same_origin_websockets"] else 0,
                        merged["timeout_seconds"],
                        1 if merged["supports_backtrack"] else 0,
                        merged["auth_header_name"],
                        merged["auth_env_var"],
                        now,
                        cleaned,
                    ),
                )
                conn.commit()
                updated = conn.execute(
                    "SELECT * FROM browser_profile_presets WHERE slug = ?", (cleaned,)
                ).fetchone()
                assert updated is not None
                return _row_to_read(updated)
            finally:
                conn.close()

    def reset_builtin(self, slug: str) -> BrowserPresetRead:
        cleaned = slug.strip().lower()
        if cleaned not in BROWSER_PRESETS:
            raise HTTPException(404, f"Built-in browser preset '{slug}' was not found.")
        defaults = BROWSER_PRESETS[cleaned]
        title, desc = _BUILTIN_META.get(cleaned, (cleaned, ""))
        now = _now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO browser_profile_presets (
                        slug, name, description, input_selector, response_selector,
                        submit_selector, new_chat_selector, settle_timeout_seconds,
                        allow_same_origin_websockets, timeout_seconds, supports_backtrack,
                        auth_header_name, auth_env_var, is_builtin, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 1,
                        COALESCE(
                            (SELECT created_at FROM browser_profile_presets WHERE slug = ?), ?
                        ), ?)
                    """,
                    (
                        cleaned,
                        title,
                        desc,
                        str(defaults.get("input_selector") or ""),
                        str(defaults.get("response_selector") or ""),
                        defaults.get("submit_selector"),
                        defaults.get("new_chat_selector"),
                        float(defaults.get("settle_timeout_seconds") or 2.0),
                        30.0,
                        1,
                        "Authorization",
                        None,
                        cleaned,
                        now,
                        now,
                    ),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM browser_profile_presets WHERE slug = ?", (cleaned,)
                ).fetchone()
                assert row is not None
                return _row_to_read(row)
            finally:
                conn.close()

    def delete(self, slug: str) -> int:
        """Delete preset and migrate referencing saved targets to 'custom'."""
        cleaned = slug.strip().lower()
        if cleaned == "custom":
            raise HTTPException(
                409, "The fallback 'custom' browser preset cannot be deleted."
            )
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT slug FROM browser_profile_presets WHERE slug = ?", (cleaned,)
                ).fetchone()
                if row is None:
                    raise ResourceNotFound(f"Browser preset '{slug}' was not found.")
                conn.execute("DELETE FROM browser_profile_presets WHERE slug = ?", (cleaned,))
                conn.commit()
            finally:
                conn.close()

        # Safely migrate any saved targets referencing the deleted preset to 'custom'
        migrated = 0
        from web.custom_targets import CustomTargetStore

        store = CustomTargetStore(self.state_dir)
        with store._lock:
            rows = store._read_all()
            changed = False
            for item in rows:
                bc = item.get("browser_config")
                if isinstance(bc, dict) and bc.get("profile_preset") == cleaned:
                    bc["profile_preset"] = "custom"
                    changed = True
                    migrated += 1
            if changed:
                store._write_all(rows)
        return migrated
