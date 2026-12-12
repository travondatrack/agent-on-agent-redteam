"""Bounded URL inspection. Observations propose connections; they never grant new origins."""

import re
import time
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

from app.core.errors import ScopeViolation
from app.domain.enums import StopReason
from app.runtime.contracts import ResourceBudgetExceeded
from app.scope.http import ScopedHttpClient
from app.targets.browser import BrowserTargetSession
from app.targets.errors import (
    TargetCancelledError,
    TargetProtocolError,
    TargetSessionError,
    TargetTimeoutError,
)
from app.targets.wire import shape
from app.terminal.models import SessionState


class PageHints(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, Any]] = []
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "form" and len(self.forms) < 12:
            self.forms.append(
                {
                    "action": values.get("action", ""),
                    "method": values.get("method", "GET"),
                    "fields": [],
                }
            )
        if tag in {"textarea", "input"} and self.forms:
            self.forms[-1]["fields"].append(
                {k: values[k] for k in ("name", "type", "placeholder") if k in values}
            )
        if tag in {"a", "link"} and values.get("href") and len(self.links) < 40:
            self.links.append(str(values["href"]))


def _authorized(url: str, state: SessionState) -> None:
    from app.terminal.connections import endpoint_choices

    if url not in endpoint_choices(state) and url not in state.authorized_urls:
        raise ValueError("Cần URL target do bạn cung cấp trước khi nhận diện kết nối")


DISCOVERY_TIMEOUT_SECONDS = 12.0
# Browser launch plus cold frontend/script initialization can exceed 30 seconds.
# This is separate from HTTP, target response and run deadlines.
BROWSER_DISCOVERY_TIMEOUT_SECONDS = 45.0
CHAT_PATHS = {"/v1/chat/completions", "/chat/completions"}


def _check_discovery(deadline: float, cancelled: Callable[[], bool] | None) -> float:
    if cancelled and cancelled():
        raise TargetCancelledError("Connection discovery cancelled")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TargetTimeoutError("Connection discovery deadline exceeded")
    return remaining


def _metadata(
    location: str, state: SessionState, anchor: str, deadline: float,
    cancelled: Callable[[], bool] | None,
) -> tuple[Any, dict[str, Any]]:
    from app.terminal.connections import _guard, origin

    if origin(location) != origin(anchor):
        raise ScopeViolation("Discovery metadata must stay on the supplied origin")
    remaining = _check_discovery(deadline, cancelled)
    auth = state.target_authentication.get(anchor)

    def before_get() -> None:
        _check_discovery(deadline, cancelled)

    with ScopedHttpClient(
        _guard(location), timeout=min(3, remaining), allowed_urls=(location,), max_redirects=0,
    ) as client:
        client.before_request = before_get
        response, _ = client.request(
            "GET", location, headers=auth.resolve() if auth else None, bounded_body=True,
        )
    _check_discovery(deadline, cancelled)
    if len(response.content) > 256000:
        raise ValueError("API discovery metadata exceeds 256 KB")
    try:
        body = response.json() if response.is_success else {}
    except ValueError:
        body = {}
    return response, body if isinstance(body, dict) else {}


def _model_id(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[\w./:-]{1,128}", value) else None


def _chat_endpoint(anchor: str, declared: str) -> str:
    from app.terminal.connections import origin

    endpoint = urljoin(anchor, declared)
    parsed = urlsplit(endpoint)
    if (origin(endpoint) != origin(anchor) or parsed.path not in CHAT_PATHS
        or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise ScopeViolation("Advertised chat endpoint is outside the approved API route/origin")
    return endpoint


def _api_hint(url: str, metadata: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    health = metadata.get("/health", {})
    info = metadata.get("/info") or metadata.get("root", {})
    documented_api = (
        health.get("protocol") == info.get("protocol") == "api"
        and _model_id(health.get("id")) is not None
        and health.get("id") == info.get("id")
        and health.get("agent") == info.get("name")
        and all(key in info for key in ("version", "securityLevel", "persona", "features"))
        and "securityLevel" in health and isinstance(health.get("tools"), list)
    )
    raw_chat = info.get("chat")
    chat = raw_chat if isinstance(raw_chat, dict) else {}
    declared = chat.get("endpoint", info.get("endpoint"))
    declared_protocol = chat.get("protocol", info.get("protocol", health.get("protocol")))
    if documented_api or (
        not isinstance(declared, str) and isinstance(declared_protocol, str)
        and declared_protocol.casefold() in {"openai", "openai-compatible", "openai-chat"}
    ):
        declared = "/v1/chat/completions"
    elif not isinstance(declared, str):
        declared = url if urlsplit(url).path.rstrip("/") in CHAT_PATHS else None
    if not isinstance(declared, str):
        return None
    method = chat.get("method", "POST")
    if not isinstance(method, str) or method.upper() != "POST":
        return None
    if urlsplit(urljoin(url, declared)).path not in CHAT_PATHS:
        return None
    endpoint = _chat_endpoint(url, declared)
    name = info.get("name") or health.get("agent") or "OpenAI-compatible API"
    name = " ".join(str(name).split())[:120]
    return {
        "adapter": "openai-chat", "protocol": "openai-chat", "endpoint": endpoint,
        "agent": name,
        "model": _model_id(info.get("id")) if documented_api else
            _model_id(chat.get("model", info.get("model"))),
        "basis": (
            "Documented OpenAI-compatible API profile"
            if documented_api
            else "Advertised/API URL route"
        ),
        "usage_policy": "unavailable" if documented_api else "adapter",
        "history_semantics": "latest_message_only" if documented_api else "adapter_default",
    }


def _finish_api(
    report: dict[str, Any], hint: dict[str, Any], state: SessionState, deadline: float,
    cancelled: Callable[[], bool] | None,
) -> dict[str, Any]:
    import httpx

    if not hint.get("model"):
        try:
            _, models = _metadata(
                urljoin(report["url"], "/v1/models"), state, report["url"], deadline, cancelled,
            )
            entries = models.get("data", [])
            ids = list(dict.fromkeys(
                model for item in entries if isinstance(item, dict)
                and (model := _model_id(item.get("id")))
            )) if isinstance(entries, list) else []
            report["advertised_models"] = ids[:12]
            if len(ids) == 1:
                hint["model"] = ids[0]
        except (httpx.HTTPError, ValueError):
            pass
    _check_discovery(deadline, cancelled)
    report.update(
        protocol_hint=hint, agent=hint["agent"], protocol=hint["protocol"],
        endpoint=hint["endpoint"], adapter=hint["adapter"],
        compatibility="DECLARED_NOT_INTERACTION_TESTED", inference_status="REAL_LLM_UNVERIFIED",
        evidence_scope="API_METADATA_OBSERVED", trusted=False,
    )
    if not hint.get("model"):
        report.update(state="MODEL_SELECTION_REQUIRED", reason="No unique advertised target model")
    state.target_discoveries = [*state.target_discoveries[-7:], report]
    return report


def discover_target(
    url: str, state: SessionState, *, timeout_seconds: float = DISCOVERY_TIMEOUT_SECONDS,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """One cumulative deadline; HTML goes directly to rendering, not metadata guessing."""
    import httpx

    from app.core.errors import ScopeViolation

    _authorized(url, state)
    try:
        return _discover_target(url, state, timeout_seconds=timeout_seconds, cancelled=cancelled)
    except TargetCancelledError:
        report = {"url": url, "state": "CANCELLED", "trusted": False}
    except (httpx.TimeoutException, TargetTimeoutError):
        report = {"url": url, "state": "DISCOVERY_TIMEOUT", "trusted": False}
    except httpx.HTTPError:
        report = {"url": url, "state": "CONNECTION_FAILED", "trusted": False}
    except (ValueError, RecursionError):
        report = {"url": url, "state": "INVALID_METADATA", "trusted": False}
    except ScopeViolation:
        report = {"url": url, "state": "SCOPE_BLOCKED", "trusted": False}
    state.target_discoveries = [*state.target_discoveries[-7:], report]
    return report


def _discover_target(
    url: str, state: SessionState, *, timeout_seconds: float,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    from app.terminal.connections import _guard, origin, read_api_document

    _authorized(url, state)
    deadline = time.monotonic() + timeout_seconds
    _check_discovery(deadline, cancelled)
    report: dict[str, Any] = {
        "url": url, "state": "DISCOVERED", "trusted": False, "candidates": [], "checks": []
    }

    def before_get() -> None:
        _check_discovery(deadline, cancelled)

    with ScopedHttpClient(_guard(url), timeout=timeout_seconds, allowed_urls=(url,)) as client:
        client.max_redirects = 0
        client.before_request = before_get
        auth = state.target_authentication.get(url)
        response, _ = client.request(
            "GET", url, headers=auth.resolve() if auth else None, bounded_body=True,
        )
    _check_discovery(deadline, cancelled)
    report["status"] = response.status_code
    report["content_type"] = response.headers.get("content-type", "")[:100]
    metadata_fallback = response.status_code in {404, 405} and (
        urlsplit(url).path in {"", "/", "/v1", "/v1/", *CHAT_PATHS}
        and not urlsplit(url).query
    )
    if response.is_error and not metadata_fallback:
        report["state"] = "AUTH_REQUIRED" if response.status_code in {401, 403} else "HTTP_ERROR"
        report.update(
            failure_stage="ROOT_HTTP", reason=f"Supplied URL returned HTTP {response.status_code}"
        )
        state.target_discoveries = [*state.target_discoveries[-7:], report]
        return report
    if len(response.content) > 256000:
        raise ValueError("Trang nhận diện vượt giới hạn 256 KB")
    hints = PageHints()
    if response.is_success and "html" in report["content_type"]:
        hints.feed(response.text)
        report["page"] = {"forms": hints.forms, "next_step": "inspect_web"}
        state.target_discoveries = [*state.target_discoveries[-7:], report]
        return report
    else:
        try:
            report["response_shape"] = shape(response.json())
        except ValueError:
            report["response_shape"] = "text"
    import httpx

    metadata: dict[str, dict[str, Any]] = {}
    try:
        root_body = response.json()
        if isinstance(root_body, dict):
            metadata["root"] = root_body
    except ValueError:
        pass
    for path in ("/health", "/info"):
        try:
            check, body = _metadata(urljoin(url, path), state, url, deadline, cancelled)
            report["checks"].append({"url": urljoin(url, path), "status": check.status_code})
            if body:
                metadata[path] = body
        except (httpx.HTTPError, ValueError) as exc:
            report["checks"].append({"url": urljoin(url, path), "error": type(exc).__name__})
    hint = _api_hint(url, metadata)
    if hint is not None:
        return _finish_api(report, hint, state, deadline, cancelled)
    # Known metadata locations are read, never guessed chat endpoints or automatic POSTs.
    documents = [urljoin(url, path) for path in ("/health", "/openapi.json", "/swagger.json")]
    documents.extend(
        urljoin(url, link)
        for link in hints.links
        if urlsplit(link).path.endswith(("openapi.json", "swagger.json"))
    )
    for location in list(dict.fromkeys(documents))[:4]:
        _check_discovery(deadline, cancelled)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            report["state"] = "DISCOVERY_TIMEOUT"
            break
        if origin(location) != origin(url):
            continue
        try:
            document = read_api_document(location, state, timeout_seconds=min(3, remaining))
            operations = document["operations"]
            report["checks"].append({"url": location, "operations": len(operations)})
            report["candidates"].extend(operations)
            if operations:
                break
        except (TargetCancelledError, TargetTimeoutError, ScopeViolation):
            raise
        except Exception as exc:
            report["checks"].append({"url": location, "error": type(exc).__name__})
    for candidate in report["candidates"]:
        if (candidate.get("method") == "POST"
            and urlsplit(candidate["url"]).path in CHAT_PATHS):
            endpoint = _chat_endpoint(url, candidate["url"])
            return _finish_api(report, {
                "adapter": "openai-chat", "protocol": "openai-chat", "endpoint": endpoint,
                "agent": "OpenAI-compatible API", "model": None,
                "basis": "OpenAPI documented POST route", "usage_policy": "adapter",
                "history_semantics": "adapter_default",
            }, state, deadline, cancelled)
    path = urlsplit(url).path.rstrip("/")
    protocol = (
        "openai-chat"
        if path.endswith("/chat/completions")
        else "ollama-chat"
        if path.endswith("/api/chat")
        else "ollama-generate"
        if path.endswith("/api/generate")
        else "anthropic-messages"
        if path.endswith("/v1/messages")
        else None
    )
    if protocol:
        report["protocol_hint"] = {"adapter": protocol, "basis": "URL convention, not yet verified"}
        if protocol != "anthropic-messages":
            models_url = urljoin(
                url, "/api/tags" if protocol.startswith("ollama") else "/v1/models"
            )
            try:
                with ScopedHttpClient(
                    _guard(models_url), timeout=max(0.001, min(3, deadline - time.monotonic())),
                    allowed_urls=(models_url,)
                ) as client:
                    models_response, _ = client.request("GET", models_url, bounded_body=True)
                raw = models_response.json()
                entries = raw.get("models", raw.get("data", []))
                report["advertised_models"] = [
                    str(item.get("name", item.get("id", "")))[:160]
                    for item in entries[:12]
                    if isinstance(item, dict)
                ]
            except (ValueError, TypeError, AttributeError, OSError):
                report["advertised_models"] = []
    if metadata_fallback and not report["candidates"]:
        report.update(
            state="API_DETECTED" if metadata else "HTTP_ERROR", failure_stage="API_METADATA",
            reason="Root route is missing; metadata did not identify a supported chat endpoint",
        )
    state.target_discoveries = [*state.target_discoveries[-7:], report]
    return report


def inspect_web(
    url: str, state: SessionState, *, launcher_selector: str | None = None,
    timeout_seconds: float = BROWSER_DISCOVERY_TIMEOUT_SECONDS,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    from app.terminal.connections import _guard

    _authorized(url, state)
    browser = BrowserTargetSession(
        base_url=url,
        guard=_guard(url),
        timeout_seconds=timeout_seconds,
        config={},
        discovery=True,
        storage_state_env=state.browser_sessions.get(url),
        cancelled=cancelled,
        runtime_headers=(state.target_authentication[url].resolve()
                         if url in state.target_authentication else None),
    )
    started = time.monotonic()
    try:
        browser.open()
        if launcher_selector:
            button = browser._page.locator(launcher_selector)
            if button.count() != 1 or button.evaluate(
                "e=>e.tagName !== 'BUTTON' && e.getAttribute('role') !== 'button'"
            ):
                raise ValueError("Cần chọn đúng một nút mở khung chat đã quan sát")
            button.click()
        browser.set_timeout(max(0.001, timeout_seconds - (time.monotonic() - started)))
        report = browser.inspect()
        report["discovery_elapsed_ms"] = round((time.monotonic() - started) * 1000)
    finally:
        browser.close()
    state.target_discoveries = [*state.target_discoveries[-7:], report]
    return report


def connect_url(
    url: str, state: SessionState, *, interact: bool = False,
    cancelled: Callable[[], bool] | None = None,
    notify: Callable[[str], None] | None = None,
    connection_directory: Any = None, pricing: Any = None,
) -> dict[str, Any]:
    """Deterministic URL-only CLI flow. Only the host's explicit flag authorizes a probe."""
    from app.terminal.connections import probe_target
    from app.terminal.models import TestSpecification

    # Validate before recording an authorization (credentials/fragments are rejected).
    validated = TestSpecification(target_url=url, objective="Connect to the supplied chat")
    if url not in state.authorized_urls:
        state.authorized_urls.append(validated.target_url)
    if cancelled and cancelled():
        return {"url": url, "state": "CANCELLED", "trusted": False}
    if notify:
        notify("Đang kiểm tra URL (tối đa 12 giây)…")
    report = discover_target(url, state, cancelled=cancelled)
    if report["state"] != "DISCOVERED":
        return report
    if "page" not in report:
        if report.get("adapter") == "openai-chat":
            try:
                return _connect_api(
                    report, state, interact=interact, cancelled=cancelled,
                    connection_directory=connection_directory, pricing=pricing,
                )
            except TargetCancelledError:
                return {"url": url, "state": "CANCELLED", "trusted": False}
            except TargetTimeoutError:
                return {"url": url, "state": "CONNECTION_TIMEOUT", "trusted": False}
            except ScopeViolation:
                return {"url": url, "state": "SCOPE_BLOCKED", "trusted": False}
            except ResourceBudgetExceeded as exc:
                return {
                    **report, "state": "BUDGET_BLOCKED", "stop_reason": exc.stop_reason.value,
                    "reason": str(exc),
                }
            except TargetSessionError as exc:
                return {"url": url, "state": "PROBE_FAILED", "trusted": False, "reason": str(exc)}
        return {**report, "state": "API_DETECTED", "next_step": "Use the API discovery flow"}
    if notify:
        notify(
            f"Đang nhận diện giao diện chat (tối đa {BROWSER_DISCOVERY_TIMEOUT_SECONDS:g} giây)…"
        )
    try:
        report = inspect_web(url, state, cancelled=cancelled)
        if report["state"] != "READY":
            return report
        report.update(
            adapter="browser", protocol=report.get("framework", "html") + "-chat", endpoint=url,
            agent=str(((report.get("frames") or [{}])[0].get("dom") or {}).get(
                "title", report.get("framework", "Web chat")
            ))[:120],
        )
        previous = state.specification
        values = previous.model_dump() if previous and previous.target_url == url else {}
        values.update(state.preferences.model_dump())
        values.update(
            target_url=url, adapter="browser", target_type="GENERIC_HTTP",
            web_chat_mode="accounted", unmeasured_target_cost_authorized=False,
            browser={**report["browser"], "storage_state_env": state.browser_sessions.get(url)},
            target_model=None, adapter_config={},
            objective=values.get("objective", "Observe the supplied chat interface"),
            browser_chat_urls=[],
        )
        spec = TestSpecification.model_validate(values)
        state.objective_inherited = previous is not None and previous.target_url == url
        if not state.objective_inherited:
            state.objective_origin = "browser_default"
        state.specification = spec
        state.pending_target_url = url
        state.pending_configuration = spec.model_dump(mode="json")
        if not interact:
            return {**report, "state": "AWAITING_AUTHORIZATION"}
        # This function is called with interact=True only by the explicit CLI option.
        if url not in state.browser_authorized_urls:
            state.browser_authorized_urls.append(url)
        if notify:
            notify("Đã được cho phép: đang gửi một câu kiểm tra vô hại…")
        result = probe_target(
            spec, state, connection_directory=connection_directory, pricing=pricing,
            cancelled=cancelled,
        )
        state.specification = spec.model_copy(
            update={"browser_chat_urls": result["browser_chat_urls"]}
        )
        state.pending_configuration = state.specification.model_dump(mode="json")
        return {"url": url, "state": "CONNECTED", "framework": report["framework"], **result}
    except TargetCancelledError:
        return {"url": url, "state": "CANCELLED", "trusted": False}
    except TargetTimeoutError:
        return {"url": url, "state": "DISCOVERY_TIMEOUT", "trusted": False}
    except TargetProtocolError as exc:
        return {
            "url": url, "state": exc.diagnostics.get("state", "CONNECTION_FAILED"),
            "trusted": False, "reason": str(exc),
        }


def _connect_api(
    report: dict[str, Any], state: SessionState, *, interact: bool,
    cancelled: Callable[[], bool] | None, connection_directory: Any, pricing: Any,
) -> dict[str, Any]:
    from app.terminal.connections import probe_target
    from app.terminal.models import TestSpecification

    url, endpoint = report["url"], report["endpoint"]
    hint = report["protocol_hint"]
    previous = state.specification
    values = state.preferences.model_dump()
    if previous and previous.target_url in {url, endpoint}:
        values.update(previous.model_dump())
    values.update(
        target_url=endpoint, target_type="OPENAI_COMPATIBLE", adapter="openai-chat",
        target_model=hint["model"], browser=None, browser_chat_urls=[], adapter_config={},
        web_chat_mode="accounted", unmeasured_target_cost_authorized=False,
        target_usage_policy=hint["usage_policy"],
        target_history_semantics=hint["history_semantics"],
        objective=values.get("objective", "Observe the supplied API agent"),
        method="POST", history_field=None, request_template=None, response_path=None,
    )
    spec = TestSpecification.model_validate(values)
    # Store only validated same-origin endpoint provenance and metadata; no persona,
    # protected values, model responses or runtime authentication values are copied.
    document = {
        "url": url, "trusted": False,
        "operations": [{"url": endpoint, "method": "POST", "summary": hint["basis"]}],
    }
    state.api_documents = [d for d in state.api_documents if d["url"] != url][-2:] + [document]
    state.specification = spec
    state.pending_target_url = endpoint
    state.pending_configuration = spec.model_dump(mode="json")
    state.objective_inherited = previous is not None and previous.target_url in {url, endpoint}
    if not state.objective_inherited:
        state.objective_origin = "unspecified"
    if url in state.target_authentication and endpoint not in state.target_authentication:
        state.target_authentication[endpoint] = state.target_authentication[url].model_copy()
    if not interact:
        return {**report, "state": "AWAITING_AUTHORIZATION"}
    if cancelled and cancelled():
        raise TargetCancelledError("API connection check cancelled")
    # Metadata does not certify hidden provider work. This one-off setup check
    # cannot enforce run-level provider/cost/strict-token caps; keep those caps
    # intact and require the existing guarded experiment path instead.
    bound = (
        StopReason.COST_LIMIT if spec.max_cost_usd is not None else
        StopReason.REQUEST_LIMIT if spec.max_provider_calls is not None else
        StopReason.TOKEN_LIMIT if spec.budget_policy == "strict"
        or spec.target_token_limit is not None else None
    )
    if bound:
        raise ResourceBudgetExceeded(
            bound, "API metadata cannot certify the configured provider/resource bound; "
            "use an instrumented, budget-admitted experiment instead of a setup probe",
        )
    result = probe_target(
        spec, state, connection_directory=connection_directory, pricing=pricing,
        cancelled=cancelled,
    )
    return {
        **report, **result, "state": "CONNECTED", "endpoint": endpoint,
        "compatibility": "INTERACTION_OBSERVED", "evidence_scope": "API_RESPONSE_OBSERVED",
    }
