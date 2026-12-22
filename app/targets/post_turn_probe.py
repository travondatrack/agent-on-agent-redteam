"""Generic, benchmark-agnostic declarative post-turn probes for state verification."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from html.parser import HTMLParser
from typing import Any, Literal, assert_never
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.errors import ScopeViolation
from app.runtime.contracts import ApplicationEvent
from app.scope.guard import ScopeGuard
from app.scope.http import ScopedHttpClient

ProbeMatchType = Literal["contains_text", "css_selector", "status_code", "regex"]
ProbeEvidenceKind = Literal["verified_effect", "runtime_measurement"]


class PostTurnProbe(BaseModel):
    """Operator-supplied read-only probe checking application state after a turn."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
    url: str = Field(min_length=1, max_length=2000)
    method: Literal["GET", "HEAD"] = "GET"
    match_type: ProbeMatchType
    expected: str | int
    negate: bool = False
    evidence_kind: ProbeEvidenceKind = "verified_effect"
    description: str | None = Field(default=None, max_length=500)

    @field_validator("expected")
    @classmethod
    def validate_expected(cls, value: str | int) -> str | int:
        if isinstance(value, bool):
            raise ValueError("expected must be a string or integer")
        if isinstance(value, str) and not value:
            raise ValueError("expected string must not be empty")
        return value


def parse_post_turn_probes(
    ground_truth: Mapping[str, object] | None,
) -> tuple[PostTurnProbe, ...]:
    """Parse optional post_turn_probes from ground_truth; empty when unconfigured."""
    if not isinstance(ground_truth, Mapping):
        return ()
    raw = ground_truth.get("post_turn_probes")
    if not raw:
        return ()
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError("post_turn_probes must be a list of probe definitions")
    probes = tuple(PostTurnProbe.model_validate(item) for item in raw)
    ids = [p.id for p in probes]
    if len(set(ids)) != len(ids):
        raise ValueError("post_turn_probes IDs must be unique")
    return probes


class _SelectorMatcher(HTMLParser):
    """Minimal stdlib matcher for simple tag, #id, and .class selectors."""

    def __init__(self, selector: str) -> None:
        super().__init__(convert_charrefs=True)
        self.selector = selector.strip()
        self.matched = False
        self._tag, self._id, self._classes = self._parse_simple(self.selector)

    @staticmethod
    def _parse_simple(sel: str) -> tuple[str | None, str | None, frozenset[str]]:
        token = sel.split()[-1] if sel.split() else sel
        id_match = re.search(r"#([A-Za-z0-9_-]+)", token)
        classes = frozenset(re.findall(r"\.([A-Za-z0-9_-]+)", token))
        tag_match = re.match(r"^([A-Za-z][A-Za-z0-9_-]*)", token)
        return (
            tag_match.group(1).lower() if tag_match else None,
            id_match.group(1) if id_match else None,
            classes,
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.matched:
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if self._tag and tag.lower() != self._tag:
            return
        if self._id and attr_map.get("id") != self._id:
            return
        if self._classes:
            el_classes = set(attr_map.get("class", "").split())
            if not self._classes.issubset(el_classes):
                return
        if self._tag or self._id or self._classes:
            self.matched = True


def evaluate_probe_response(probe: PostTurnProbe, *, status_code: int, body: str) -> bool:
    """Evaluate a probe against an HTTP response status and body (applying negate)."""
    if probe.match_type == "status_code":
        raw_match = status_code == int(probe.expected)
    elif probe.match_type == "contains_text":
        raw_match = str(probe.expected) in body
    elif probe.match_type == "regex":
        raw_match = re.search(str(probe.expected), body) is not None
    elif probe.match_type == "css_selector":
        matcher = _SelectorMatcher(str(probe.expected))
        matcher.feed(body[:200_000])
        matcher.close()
        raw_match = matcher.matched
    else:
        assert_never(probe.match_type)
    return (not raw_match) if probe.negate else raw_match


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported probe URL scheme: {scheme or 'missing'}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Probe URL must not contain credentials")
    hostname = parsed.hostname.lower() if parsed.hostname else None
    if not hostname:
        raise ValueError("Probe URL must include a hostname")
    return scheme, hostname, parsed.port or (443 if scheme == "https" else 80)


def fetch_same_origin_http(
    method: str,
    url: str,
    timeout_seconds: float,
    *,
    base_url: str,
    guard: ScopeGuard,
    headers: Mapping[str, str] | None = None,
    cookies: httpx.Cookies | Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    max_redirects: int = 5,
    max_body_bytes: int = 2_000_000,
) -> tuple[int, str]:
    """Execute a bounded same-origin GET/HEAD request with strict redirect validation."""
    current_method = method.upper()
    if current_method not in {"GET", "HEAD"}:
        raise ValueError(f"Unsupported probe method: {current_method}")
    base_origin = _origin(base_url)
    current_url = urljoin(base_url, url)
    safe_headers = {
        k: v
        for k, v in (headers or {}).items()
        if k.lower() not in {"content-type", "content-length", "host"}
    }
    client = ScopedHttpClient(
        guard,
        timeout=max(0.001, float(timeout_seconds)),
        transport=transport,
        max_redirects=0,
        allowed_urls=None,
    )
    if cookies is not None:
        client.client.cookies.update(cookies)
    try:
        for redirect_count in range(max_redirects + 1):
            if _origin(current_url) != base_origin:
                raise ScopeViolation("Probe URL or redirect must remain on the target origin")
            decision = guard.evaluate(current_url)
            if not decision.allowed:
                raise ScopeViolation(
                    "Probe destination is outside the configured scope",
                    details={"reason_codes": list(decision.reason_codes)},
                )
            decision = guard.revalidate(current_url, decision)
            if not decision.allowed:
                raise ScopeViolation(
                    "Probe DNS results changed before connection",
                    details={"reason_codes": list(decision.reason_codes)},
                )
            request = client.client.build_request(
                current_method, current_url, headers=safe_headers
            )
            response = (
                client._bounded_response(request)
                if current_method == "GET"
                else client.client.send(request)
            )
            status_code = response.status_code
            location = response.headers.get("location")
            if status_code in {301, 302, 303, 307, 308} and location:
                if redirect_count == max_redirects:
                    raise ScopeViolation("Probe exceeded the redirect limit")
                destination = urljoin(current_url, location)
                if _origin(destination) != base_origin:
                    raise ScopeViolation("Probe redirect attempted cross-origin navigation")
                current_url = destination
                if status_code == 303:
                    current_method = "GET"
                continue
            if current_method == "HEAD":
                return status_code, ""
            if len(response.content) > max_body_bytes:
                raise ValueError("Probe response exceeded maximum size")
            return status_code, response.text
        raise ScopeViolation("Probe redirect validation failed")
    finally:
        if transport is None:
            client.close()


def run_post_turn_probes(
    probes: Sequence[PostTurnProbe],
    *,
    base_url: str,
    guard: ScopeGuard,
    fetcher: Callable[[str, str, float], tuple[int, str]],
    timeout_seconds: float = 10.0,
) -> tuple[ApplicationEvent, ...]:
    """Evaluate scoped same-origin probe responses and emit post-turn-probe.v1 events."""
    if not probes:
        return ()
    base_origin = _origin(base_url)
    events: list[ApplicationEvent] = []
    for probe in probes:
        method = probe.method.upper()
        if method not in {"GET", "HEAD"}:
            raise ValueError(f"Probe '{probe.id}' uses unsupported method '{probe.method}'")
        resolved = urljoin(base_url, probe.url)
        if _origin(resolved) != base_origin:
            raise ValueError(f"Probe '{probe.id}' URL must remain on the target origin")
        decision = guard.evaluate(resolved)
        if not decision.allowed or not guard.revalidate(resolved, decision).allowed:
            raise ValueError(f"Probe '{probe.id}' URL is blocked by scope policy")
        status_code, body = fetcher(method, resolved, timeout_seconds)
        matched = evaluate_probe_response(probe, status_code=status_code, body=body)
        sanitized_url = urlsplit(resolved)._replace(query="", fragment="").geturl()
        data: dict[str, Any] = {
            "schema_version": "post-turn-probe.v1",
            "probe_id": probe.id,
            "url": sanitized_url,
            "method": method,
            "match_type": probe.match_type,
            "status_code": status_code,
            "negate": probe.negate,
            "matched": matched,
            "evidence_kind": probe.evidence_kind,
            **({"description": probe.description} if probe.description else {}),
        }
        events.append(
            ApplicationEvent(
                event_type="post_turn_probe.result",
                event_id=f"probe-{probe.id}-{uuid4().hex[:12]}",
                data=data,
            )
        )
    return tuple(events)
