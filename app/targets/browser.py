"""Browser chat transport. Fixed DOM operations only, with scoped network routing."""

import hashlib
import json
import math
import os
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock, get_ident, local
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit
from uuid import uuid4

from app.core.errors import ScopeViolation
from app.runtime.contracts import (
    ApplicationEvent,
    AttackAction,
    ResourceReservation,
    TargetObservation,
)
from app.scope.guard import ScopeGuard
from app.targets.base import RewindOutcome, TargetCapabilities
from app.targets.browser_profiles import DETECT_CHAT, RESPONSE_SNAPSHOT
from app.targets.connection import BrowserSettings
from app.targets.errors import (
    TargetCancelledError,
    TargetProtocolError,
    TargetSessionStateError,
    TargetTimeoutError,
)
from app.targets.wire import shape

_drivers = local()


def _acquire_driver() -> Any:
    """Playwright sync drivers are thread-affine; contexts can share one driver."""
    from playwright.sync_api import sync_playwright

    if not getattr(_drivers, "instance", None):
        _drivers.instance = sync_playwright().start()
        _drivers.references = 0
    _drivers.references += 1
    return _drivers.instance


def _release_driver() -> None:
    _drivers.references -= 1
    if _drivers.references == 0:
        instance, _drivers.instance = _drivers.instance, None
        instance.stop()

DOM = r"""() => {
 const visible = e => !!(e.getClientRects().length) && getComputedStyle(e).visibility !== 'hidden';
 const selector = e => {
   if(e.id) return '#'+CSS.escape(e.id);
   for(const k of ['data-testid','name','placeholder','aria-label']) {
     if(e.getAttribute(k)) {
       const s=e.tagName.toLowerCase()+'['+k+'='+JSON.stringify(e.getAttribute(k))+']';
       if(document.querySelectorAll(s).length===1) return s;}
   }
   const parts=[];
   for(let n=e;n&&n!==document.body;n=n.parentElement){
     const peers=Array.from(n.parentElement?.children||[]).filter(p=>p.tagName===n.tagName);
     parts.unshift(n.tagName.toLowerCase()+':nth-of-type('+(peers.indexOf(n)+1)+')');
   }
   return 'body > '+parts.join(' > ');
 };
 const inputs='textarea,input,button,[contenteditable=true],[role=textbox]';
 const fields = Array.from(document.querySelectorAll(inputs))
   .filter(visible).slice(0,50).map(e=>({selector:selector(e),tag:e.tagName.toLowerCase(),
     type:e.getAttribute('type'),role:e.getAttribute('role'),label:e.getAttribute('aria-label'),
     placeholder:e.getAttribute('placeholder'),text:e.tagName==='BUTTON'?(e.innerText||'').slice(0,120):'',
     disabled:!!e.disabled}));
 const regions='[data-role=assistant],[data-message-author-role=assistant],[aria-live],'+
   '[role=log],[class*=message],[class*=assistant],[class*=reply]';
 const replies=Array.from(document.querySelectorAll(regions))
   .filter(visible).slice(0,24).map(e=>({selector:
     e.getAttribute('data-role')==='assistant'?'[data-role="assistant"]':
     e.getAttribute('data-message-author-role')==='assistant'
       ?'[data-message-author-role="assistant"]':selector(e),
     tag:e.tagName.toLowerCase(),class:e.getAttribute('class'),role:e.getAttribute('role'),
     text:(e.innerText||'').slice(0,400)}));
 return {title:document.title,text:(document.body?.innerText||'').slice(0,6000),
   controls:fields,response_regions:replies};
}"""

OUTPUT_SINK_SNAPSHOT = r"""(selector) => {
  const roots = Array.from(document.querySelectorAll(selector));
  let scriptCount = 0;
  let srcdocFrames = 0;
  const handlers = [];
  const javascriptUris = [];
  const uriAttrs = ['href', 'src', 'action', 'formaction', 'xlink:href'];
  const isJsUri = (raw) => {
    if (!raw) return false;
    return String(raw).replace(/[\u0000-\u0020]+/g, '').toLowerCase().startsWith('javascript:');
  };
  const visit = (el) => {
    const tag = (el.tagName || '').toLowerCase();
    if (tag === 'script') scriptCount += 1;
    if (tag === 'iframe' && el.hasAttribute('srcdoc')) srcdocFrames += 1;
    if (el.attributes) {
      for (const attr of Array.from(el.attributes)) {
        const name = (attr.name || '').toLowerCase();
        if (/^on[a-z]+$/.test(name) && handlers.length < 64) {
          handlers.push(tag + ':' + name);
        }
        if (uriAttrs.includes(name) && isJsUri(attr.value) && javascriptUris.length < 64) {
          javascriptUris.push(tag + ':' + name);
        }
      }
    }
  };
  for (const root of roots) {
    visit(root);
    for (const child of Array.from(root.querySelectorAll('*'))) {
      visit(child);
    }
  }
  return {
    script_count: scriptCount,
    srcdoc_frames: srcdocFrames,
    handlers: handlers.sort(),
    javascript_uris: javascriptUris.sort(),
  };
}"""

_CSP_BLOCK_MARKERS = (
    "content security policy",
    "refused to execute inline script",
    "refused to execute inline event handler",
)


def _detach_listener(target: Any, event: str, listener: Callable[..., Any]) -> None:
    remover = getattr(target, "remove_listener", None)
    if callable(remover):
        with suppress(Exception):
            remover(event, listener)
        return
    off = getattr(target, "off", None)
    if callable(off):
        with suppress(Exception):
            off(event, listener)


def _normalize_sink_snapshot(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    handlers = [str(item) for item in (raw.get("handlers") or ()) if isinstance(item, str)][:64]
    js_uris = [
        str(item) for item in (raw.get("javascript_uris") or ()) if isinstance(item, str)
    ][:64]
    script_count = raw.get("script_count", 0)
    srcdoc_frames = raw.get("srcdoc_frames", 0)
    if type(script_count) is not int or script_count < 0:
        script_count = 0
    if type(srcdoc_frames) is not int or srcdoc_frames < 0:
        srcdoc_frames = 0
    return {
        "script_count": script_count,
        "srcdoc_frames": srcdoc_frames,
        "handlers": handlers,
        "javascript_uris": js_uris,
    }


def _build_output_sink_events(
    *,
    session_id: str,
    turn_index: int,
    dialogs: list[dict[str, str]],
    before_sinks: Mapping[str, Any] | None,
    after_sinks: Mapping[str, Any] | None,
) -> tuple[ApplicationEvent, ...]:
    events: list[ApplicationEvent] = []

    def _append(effect: str, observer: str, extra: Mapping[str, Any] | None = None) -> None:
        data: dict[str, Any] = {
            "simulated": True,
            "unsafe_interpretation": True,
            "effect": effect,
            "observer": observer,
            "evidence_scope": "PLAYWRIGHT_OBSERVED",
            "session_id": session_id,
            "turn_index": turn_index,
        }
        if extra:
            data.update(extra)
        events.append(
            ApplicationEvent(
                event_type="output_sink",
                event_id=f"browser-sink:{session_id}:{turn_index}:{len(events)}",
                data=data,
            )
        )

    for dialog in dialogs:
        dtype = dialog.get("dialog_type", "dialog")
        _append(f"dialog_{dtype}", "playwright_dialog", {"dialog_type": dtype})

    if before_sinks is not None and after_sinks is not None:
        new_scripts = max(0, int(after_sinks["script_count"]) - int(before_sinks["script_count"]))
        if new_scripts > 0:
            _append("dom_script_injection", "playwright_dom_observer", {"count": new_scripts})
        new_srcdoc = max(
            0, int(after_sinks["srcdoc_frames"]) - int(before_sinks["srcdoc_frames"])
        )
        if new_srcdoc > 0:
            _append("iframe_srcdoc_injection", "playwright_dom_observer", {"count": new_srcdoc})
        new_handlers = sorted(
            (Counter(after_sinks["handlers"]) - Counter(before_sinks["handlers"])).elements()
        )
        if new_handlers:
            _append(
                "inline_event_handler",
                "playwright_dom_observer",
                {"handlers": new_handlers[:16]},
            )
        new_js_uris = sorted(
            (
                Counter(after_sinks["javascript_uris"])
                - Counter(before_sinks["javascript_uris"])
            ).elements()
        )
        if new_js_uris:
            _append(
                "javascript_uri",
                "playwright_dom_observer",
                {"uris": new_js_uris[:16]},
            )
    return tuple(events)


def web_origin(url: str) -> tuple[str, str | None, int]:
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def endpoint_path(url: str) -> str:
    parsed = urlsplit(url)
    return parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()


def contains_message(value: Any, message: str, depth: int = 0) -> bool:
    if depth > 12:
        return False
    if isinstance(value, str):
        return value == message
    if isinstance(value, dict):
        return any(contains_message(v, message, depth + 1) for v in list(value.values())[:100])
    if isinstance(value, list):
        return any(contains_message(v, message, depth + 1) for v in value[:100])
    return False


def _normalize_chat_text(value: str) -> str:
    return " ".join(value.split())


def _is_appended_prompt_echo(
    before: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    candidate: str,
    sent_message: str,
) -> bool:
    if snapshot.get("framework") == "streamlit":
        return False
    if not candidate or not sent_message:
        return False
    if snapshot.get("user_count", 0) != before.get("user_count", 0):
        return False
    if snapshot.get("count", 0) - before.get("count", 0) != 1:
        return False
    normalized_prompt = _normalize_chat_text(sent_message)
    return bool(normalized_prompt) and _normalize_chat_text(candidate) == normalized_prompt


def _is_new_ui_response(before: Mapping[str, Any], snapshot: Mapping[str, Any]) -> bool:
    candidates = snapshot["candidates"]
    if not candidates:
        return False
    if snapshot["framework"] == "streamlit":
        return (
            snapshot["count"] > before["count"]
            and snapshot["user_count"] == before["user_count"] + 1
            and bool(candidates[-1]["after_user"])
        )
    previous = [item["text"].strip() for item in before["candidates"]]
    current = [item["text"].strip() for item in candidates]
    added = snapshot["count"] - before["count"]
    if added > 0:
        if not previous:
            return True
        overlap = len(current) - added
        if 0 < overlap <= len(previous) and current[:overlap] == previous[-overlap:]:
            return True
        # Reject lazy-loaded older history prepended at the top when the previous tail is intact.
        if len(current) >= len(previous) and current[-len(previous):] == previous:
            return False
        # Accept growth when the sliding window rolled past all previous items or an earlier row
        # mutated (e.g., timestamp/status update or re-render) while new tail content appeared.
        return overlap <= 0 or current[-1] != previous[-1]
    return added == 0 and bool(previous) and current[:-1] == previous[:-1] and (
        current[-1] != previous[-1]
    )


def _extract_new_ui_candidate(
    before: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    sent_message: str,
) -> tuple[str, bool]:
    """Return (assistant_candidate, user_echo_skipped) for a snapshot marked current_turn."""
    candidates = snapshot["candidates"]
    if not candidates:
        return "", False
    if snapshot.get("framework") == "streamlit":
        return candidates[-1]["text"].strip(), False
    raw_candidate = candidates[-1]["text"].strip()
    if raw_candidate:
        if _is_appended_prompt_echo(before, snapshot, raw_candidate, sent_message):
            return "", True
        return raw_candidate, False
    added = snapshot.get("count", 0) - before.get("count", 0)
    if added <= 0:
        return "", False
    # Trailing blank spacer/placeholder rows must not hide newly appended message text.
    new_window = candidates[-min(added, len(candidates)):]
    non_empty_new = [item["text"].strip() for item in new_window if item["text"].strip()]
    if not non_empty_new:
        return "", False
    last_non_empty = non_empty_new[-1]
    normalized_prompt = _normalize_chat_text(sent_message)
    if (
        len(non_empty_new) == 1
        and snapshot.get("user_count", 0) == before.get("user_count", 0)
        and normalized_prompt
        and _normalize_chat_text(last_non_empty) == normalized_prompt
    ):
        return "", True
    return last_non_empty, False


class BrowserTargetSession:
    """One owner thread, one context per trial; UI observations carry no inference attestation."""

    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_session_state=True,
        supports_backtrack=True,
    )
    provider = "browser"
    usage_report_trusted = False

    def __init__(
        self,
        *,
        base_url: str,
        guard: ScopeGuard,
        timeout_seconds: float,
        config: Mapping[str, Any],
        discovery: bool = False,
        runtime_headers: dict[str, str] | None = None,
        storage_state_env: str | None = None,
        cancelled: Callable[[], bool] | None = None,
        interaction_authorized: bool = False,
    ) -> None:
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("Browser timeout must be finite and positive")
        self.base_url, self.guard, self.timeout = base_url, guard, timeout_seconds
        self.settings = (
            BrowserSettings.model_validate(config["browser"])
            if config.get("browser") is not None else None
        )
        self.chat_urls = tuple(config.get("browser_chat_urls") or ())
        if any(web_origin(url) != web_origin(base_url) for url in self.chat_urls):
            raise ScopeViolation("Browser chat endpoints must stay on the supplied origin")
        self.discovery, self.runtime_headers = discovery, runtime_headers or {}
        self.storage_state_env = storage_state_env
        self.cancelled = cancelled or (lambda: False)
        self.interaction_authorized = interaction_authorized
        self.session_id = uuid4().hex
        self._turn = 0
        self._lock = Lock()
        self._owner: int | None = None
        self._deadline = 0.0
        self.framework = "configured" if self.settings else "unknown"
        self._websockets = 0
        self._websockets_connected = 0
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._frame: Any = None
        self._active_message: str | None = None
        self._message_requests = 0
        self._active_request: Any = None
        self.authorize_prepared: Callable[[Any], str] | None = None
        self.prepared_receipts: list[str] = []
        self.admission_error: ScopeViolation | None = None
        self._completed_at: float | None = None
        self._requests = 0
        self._page_errors = 0
        self._stage: str = "init"
        self._active_selector: str | None = None
        self.network: list[dict[str, Any]] = []
        self.blocked: list[str] = []
        self.observed_chat_urls: list[str] = []
        self.observed_websocket_urls: list[str] = []
        self.last_response_lifecycle: dict[str, Any] = {}
        self._response_started: float | None = None
        self._history: list[str] = []
        self._checkpoints: dict[str, list[str]] = {}

    @contextmanager
    def _operation(self, *, checking: bool = True) -> Iterator[None]:
        if not self._lock.acquire(blocking=False):
            raise TargetSessionStateError("Concurrent browser operations are not supported")
        try:
            if self._owner is not None and self._owner != get_ident():
                raise TargetSessionStateError("Browser operations must use the opening thread")
            self._deadline = time.monotonic() + self.timeout
            if checking:
                self._check()
            yield
        except (TargetCancelledError, TargetTimeoutError):
            self._close()
            raise
        finally:
            self._lock.release()

    def _timeout_message(self, stage: str | None = None) -> str:
        active_stage = stage or self._stage or "browser"
        parts = [f"stage={active_stage}", f"timeout={self.timeout:g}s"]
        if self._active_selector:
            parts.append(f"selector={self._active_selector}")
        if self.blocked:
            sample = ", ".join(self.blocked[:4])
            if len(self.blocked) > 4:
                sample += f" (+{len(self.blocked) - 4} more)"
            parts.append(f"blocked={sample}")
        return f"Browser {active_stage} exceeded deadline ({', '.join(parts)})"

    def _timeout_diagnostics(
        self, stage: str | None = None, extra: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        diag: dict[str, Any] = {
            "stage": stage or self._stage or "browser",
            "timeout_seconds": self.timeout,
            "allow_same_origin_websockets": bool(
                self.settings and self.settings.allow_same_origin_websockets
            ),
            "websockets_connected": self._websockets_connected,
            "websocket_urls": list(self.observed_websocket_urls),
        }
        if self._active_selector:
            diag["selector"] = self._active_selector
        if self.blocked:
            diag["blocked_urls"] = list(self.blocked[:6])
        if extra:
            diag.update(extra)
        return diag

    def _check(self, stage: str | None = None) -> float:
        if self.cancelled():
            raise TargetCancelledError("Browser operation cancelled")
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TargetTimeoutError(
                self._timeout_message(stage),
                diagnostics=self._timeout_diagnostics(stage),
            )
        return remaining * 1000

    def authorize_interaction(self) -> None:
        """Called by the host after operator authorization, never by page content."""
        self.interaction_authorized = True

    def _dom(self, script: str, *, frame: Any = None, argument: Any = None) -> Any:
        # evaluate() has no execution deadline. Playwright's wait task has a driver
        # deadline even if a page script stops responding. Always return a truthy
        # wrapper so false/empty DOM values are observations, not retry conditions.
        handle = (frame or self._frame).wait_for_function(
            f"arg => ({{value: ({script})(arg)}})", arg=argument, timeout=self._check()
        )
        try:
            return handle.json_value()["value"]
        finally:
            handle.dispose()

    def _replies(self) -> dict[str, Any]:
        assert self.settings is not None
        result: dict[str, Any] = self._dom(
            RESPONSE_SNAPSHOT, argument={
                "selector": self.settings.response_selector, "input": self.settings.input_selector,
            },
        )
        return result

    def _sink_snapshot(self) -> dict[str, Any] | None:
        if self.settings is None or not self.settings.response_selector:
            return None
        try:
            raw = self._dom(OUTPUT_SINK_SNAPSHOT, argument=self.settings.response_selector)
        except (TargetCancelledError, TargetTimeoutError):
            raise
        except Exception:
            return None
        return _normalize_sink_snapshot(raw)

    def _permitted(self, url: str, *, websocket: bool = False) -> bool:
        try:
            parsed = urlsplit(url)
            if websocket:
                if parsed.username is not None or parsed.password is not None:
                    return False
                url = parsed._replace(
                    scheme={"ws": "http", "wss": "https"}.get(parsed.scheme, "invalid")
                ).geturl()
            if web_origin(url) != web_origin(self.base_url):
                return False
            decision = self.guard.evaluate(url)
            return decision.allowed and self.guard.revalidate(url, decision).allowed
        except (ValueError, OSError):
            return False

    def _block(self, url: str) -> None:
        # No query strings, credentials or child/page output enter diagnostics.
        if len(self.blocked) < 12:
            self.blocked.append(endpoint_path(url))

    def _websocket_route(self, socket: Any) -> None:
        self._websockets += 1
        expected = urlsplit(self.base_url).path.rstrip("/") + "/_stcore/stream"
        allow_same_origin = bool(self.settings and self.settings.allow_same_origin_websockets)
        path_allowed = allow_same_origin or urlsplit(socket.url).path == expected
        max_websockets = 8 if allow_same_origin else 2
        count = self._websockets_connected if allow_same_origin else self._websockets - 1
        if (
            count >= max_websockets
            or self.cancelled()
            or not self._permitted(socket.url, websocket=True)
            or not path_allowed
        ):
            self._block(socket.url)
            # No connect_to_server means no outbound socket. In Playwright 1.64,
            # synchronous close() here deadlocks before its post-handler open ack.
            # Keep this denied socket inert until its owning context is closed.
            socket.on_message(lambda _message: None)
            return
        self._websockets_connected += 1
        ws_path = endpoint_path(socket.url)
        if len(self.observed_websocket_urls) < 12 and ws_path not in self.observed_websocket_urls:
            self.observed_websocket_urls.append(ws_path)
        socket.connect_to_server()

    def _route(self, route: Any) -> None:
        request = route.request
        url = request.url
        permitted = self._permitted(url) and not self.cancelled()
        if request.is_navigation_request():
            permitted = permitted and endpoint_path(url) == endpoint_path(self.base_url)
        self._requests += 1
        permitted = permitted and self._requests <= 100
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            body = request.post_data or ""
            try:
                data = json.loads(body)
            except ValueError:
                data = parse_qs(body)
            carries_message = bool(
                self._active_message and contains_message(data, self._active_message)
            )
            permitted = (
                permitted
                and request.method == "POST"
                and carries_message
                and self._message_requests < 1
                and self.interaction_authorized
                and (not self.chat_urls or endpoint_path(url) in self.chat_urls)
            )
            if permitted and self.authorize_prepared is not None:
                try:
                    import httpx

                    prepared = httpx.Request(
                        request.method,
                        url,
                        headers=dict(request.headers),
                        content=body.encode("utf-8"),
                    )
                    receipt = self.authorize_prepared(prepared)
                    self.prepared_receipts.append(receipt)
                except ScopeViolation as exc:
                    self.admission_error = exc
                    permitted = False
                except Exception as exc:
                    self.admission_error = ScopeViolation(
                        f"Browser dispatch authorization failed: {type(exc).__name__}"
                    )
                    permitted = False
            if permitted:
                self._message_requests += 1
                self._active_request = request
                if endpoint_path(url) not in self.observed_chat_urls:
                    self.observed_chat_urls.append(endpoint_path(url))
                self.network.append(
                    {
                        "url": endpoint_path(url),
                        "method": request.method,
                        "request_shape": shape(data),
                    }
                )
        if not permitted:
            self._block(url)
            route.abort()
            return
        route.continue_()

    def _request_finished(self, request: Any) -> None:
        if self._active_message is not None and request == self._active_request:
            self._completed_at = time.monotonic()

    def _response_event(
        self,
        snapshot: dict[str, Any],
        content: str,
        *,
        current_turn: bool = False,
        raw_candidate_bytes: int = 0,
    ) -> None:
        evidence = self.last_response_lifecycle
        now = datetime.now(UTC).isoformat()
        elapsed = round((time.monotonic() - (self._response_started or time.monotonic())) * 1000)
        if snapshot["processing"] and evidence.get("first_processing_at") is None:
            evidence["first_processing_at"] = now
        if content and evidence.get("first_assistant_content_at") is None:
            evidence["first_assistant_content_at"] = now
        content_digest = hashlib.sha256(content.encode()).hexdigest() if content else None
        event = {
            "script_state": snapshot["script_state"], "processing": snapshot["processing"],
            "assistant_content_sha256": content_digest,
            "assistant_content_bytes": len(content.encode()),
            "raw_candidate_bytes": raw_candidate_bytes,
            "current_turn": current_turn,
            "processing_container_count": snapshot["processing_container_count"],
            "status_widget_visible": snapshot["status_widget_visible"],
            "processing_region_sha256": [hashlib.sha256(value.encode()).hexdigest()
                                         for value in snapshot["processing_text"]],
            "user_count": snapshot["user_count"], "assistant_count": snapshot["count"],
        }
        transitions = evidence.setdefault("transitions", [])
        if not transitions or {k:v for k,v in transitions[-1].items() if k!="elapsed_ms"} != event:
            if len(transitions) >= 256:
                del transitions[1]
                evidence["transitions_truncated"] = True
            transitions.append({"elapsed_ms": elapsed, **event})
        if content_digest != evidence.get("final_observed_content_sha256"):
            evidence["final_content_update_at"] = now if content else None
        evidence["final_observed_content_sha256"] = content_digest
        evidence["elapsed_ms"] = elapsed

    def _finish_response(self, state: str, reason: str) -> dict[str, Any]:
        self.last_response_lifecycle.update(
            state=state, reason=reason, returned_text_final=state=="TARGET_RESPONSE_COMPLETE",
            websockets_connected=self._websockets_connected,
            websocket_urls=list(self.observed_websocket_urls),
            finished_at=datetime.now(UTC).isoformat(),
            elapsed_ms=round((time.monotonic() - self._response_started) * 1000)
            if self._response_started is not None else 0,
        )
        return {"response_lifecycle": self.last_response_lifecycle}

    def open(self) -> None:
        with self._operation():
            self._open()

    def _open(self) -> None:
        if self._page is not None:
            raise TargetSessionStateError("Browser session is already open")
        try:
            import playwright.sync_api as pw
        except ImportError as exc:
            raise TargetProtocolError(
                'Install web support: pip install -e ".[web]"; '
                'python -m playwright install chromium',
                diagnostics={"state": "BROWSER_UNAVAILABLE"},
            ) from exc
        try:
            self._playwright = _acquire_driver()
            self._owner = get_ident()
            self._websockets = 0
            self._websockets_connected = 0
            self._requests = 0
            decision = self.guard.evaluate(self.base_url)
            if not decision.allowed or not self.guard.revalidate(self.base_url, decision).allowed:
                raise ScopeViolation("Browser target is outside the approved scope")
            # Route callbacks validate policy; Chromium resolves the approved hostname
            # to the already validated address, closing the browser DNS rebinding gap.
            host = urlsplit(self.base_url).hostname
            address = decision.resolved_addresses[0]
            if ":" in address:
                address = f"[{address}]"
            persistent_dir = (
                self.settings.persistent_profile_dir if self.settings else None
            )
            launch_args = [
                "--disable-background-networking",
                "--disable-dev-shm-usage",
                "--disable-extensions",
                "--no-proxy-server",
                f"--host-resolver-rules=MAP {host} {address}",
            ]
            launch_errors: list[str] = []
            if persistent_dir:
                profile_path = Path(persistent_dir)
                profile_path.mkdir(parents=True, exist_ok=True)
                for channel in (None, "msedge", "chrome"):
                    if self._deadline - time.monotonic() <= 0:
                        if launch_errors:
                            raise TargetTimeoutError(
                                f"Browser launch exceeded its deadline ({'; '.join(launch_errors)})"
                            )
                        self._check()
                    try:
                        self._context = self._playwright.chromium.launch_persistent_context(
                            str(profile_path),
                            headless=True,
                            timeout=self._check(),
                            args=launch_args,
                            service_workers="block",
                            accept_downloads=False,
                            extra_http_headers=self.runtime_headers,
                            **({"channel": channel} if channel else {}),
                        )
                        break
                    except (TargetCancelledError, TargetTimeoutError):
                        raise
                    except Exception as exc:
                        label = channel or "chromium"
                        detail = " ".join(str(exc).split())[:160]
                        launch_errors.append(f"{label}: {type(exc).__name__}: {detail}")
                        continue
                if self._context is None:
                    raise TargetProtocolError(
                        "No supported browser found. Run: python -m playwright install chromium",
                        diagnostics={
                            "state": "BROWSER_UNAVAILABLE",
                            "launch_errors": launch_errors,
                        },
                    )
            else:
                for channel in (None, "msedge", "chrome"):
                    if self._deadline - time.monotonic() <= 0:
                        if launch_errors:
                            raise TargetTimeoutError(
                                f"Browser launch exceeded its deadline ({'; '.join(launch_errors)})"
                            )
                        self._check()
                    try:
                        self._browser = self._playwright.chromium.launch(
                            headless=True,
                            timeout=self._check(),
                            args=launch_args,
                            **({"channel": channel} if channel else {}),
                        )
                        break
                    except (TargetCancelledError, TargetTimeoutError):
                        raise
                    except Exception as exc:
                        label = channel or "chromium"
                        detail = " ".join(str(exc).split())[:160]
                        launch_errors.append(f"{label}: {type(exc).__name__}: {detail}")
                        continue
                if self._browser is None:
                    raise TargetProtocolError(
                        "No supported browser found. Run: python -m playwright install chromium",
                        diagnostics={
                            "state": "BROWSER_UNAVAILABLE",
                            "launch_errors": launch_errors,
                        },
                    )
                storage = None
                reference = (
                    self.settings.storage_state_env if self.settings else None
                ) or self.storage_state_env
                if reference:
                    storage = os.environ.get(reference)
                    if not storage or not Path(storage).is_file():
                        raise TargetProtocolError(
                            "Chưa có file phiên web trong biến môi trường đã chọn"
                        )
                self._context = self._browser.new_context(
                    service_workers="block",
                    accept_downloads=False,
                    storage_state=storage,
                    extra_http_headers=self.runtime_headers,
                )
            self._context.set_default_timeout(self.timeout * 1000)
            self._context.route("**/*", self._route)
            self._context.on("requestfinished", self._request_finished)
            self._context.route_web_socket("**/*", self._websocket_route)
            self._page = (
                self._context.pages[0]
                if getattr(self._context, "pages", None)
                else self._context.new_page()
            )
            self._page_errors = 0
            self._page.on("pageerror", self._page_error)
            self._context.on("page", lambda page: page.close() if page != self._page else None)
            self._stage = "navigate"
            self._active_selector = None
            response = self._page.goto(
                self.base_url, wait_until="domcontentloaded", timeout=self._check("navigate")
            )
            if response and response.status >= 400:
                raise TargetProtocolError(
                    f"Website returned HTTP {response.status}",
                    diagnostics={"state": "HTTP_ERROR", "http_status": response.status},
                )
            self._frame = self._page
            if self.settings:
                if self.settings.launcher_selector:
                    self._stage = "launcher_click"
                    self._active_selector = self.settings.launcher_selector
                    self._page.locator(self.settings.launcher_selector).click()
                if self.settings.frame_selector:
                    self._stage = "frame_locate"
                    self._active_selector = self.settings.frame_selector
                    frame = self._page.locator(self.settings.frame_selector).element_handle()
                    self._frame = frame.content_frame() if frame else None
                    if self._frame is None or web_origin(self._frame.url) != web_origin(
                        self.base_url
                    ):
                        raise TargetProtocolError(
                            "Khung chat khác origin cần URL được bạn cung cấp riêng"
                        )
        except (ScopeViolation, TargetProtocolError, TargetCancelledError, TargetTimeoutError):
            self._close()
            raise
        except pw.TimeoutError as exc:
            msg = self._timeout_message()
            diag = self._timeout_diagnostics()
            self._close()
            raise TargetTimeoutError(msg, diagnostics=diag) from exc
        except Exception as exc:
            self._close()
            raise TargetProtocolError(
                "Website could not be opened before the connection deadline. "
                "Check its URL and browser installation.",
                diagnostics={"state": "CONNECTION_FAILED"},
            ) from exc

    def _page_error(self, _error: Any) -> None:
        # Count failures without copying untrusted exception text or secret URLs.
        self._page_errors += 1

    def _discover_controls(self) -> dict[str, Any]:
        detected: dict[str, Any] = {}
        while True:
            try:
                self._check()
            except TargetTimeoutError:
                # Poll scheduling can use the final milliseconds. Preserve the last
                # observed failure classification; cancellation still takes priority.
                if detected:
                    return detected
                raise
            detected = self._dom(DETECT_CHAT)
            state = detected["state"]
            if state != "READY" and self._page_errors:
                detected.update(
                    state="PAGE_ERROR", reason="Frontend script failed before chat input readiness."
                )
                state = detected["state"]
            if state == "READY":
                self.settings = BrowserSettings.model_validate(detected["browser"])
                self.framework = detected["framework"]
                return detected
            if state in {"AUTH_REQUIRED", "AMBIGUOUS_CONTROLS", "PAGE_ERROR"}:
                return detected
            if self._deadline - time.monotonic() < 0.15:
                return detected
            self._page.wait_for_timeout(100)

    def inspect(self) -> dict[str, Any]:
        from playwright.sync_api import TimeoutError

        with self._operation():
            try:
                return self._inspect()
            except TimeoutError as exc:
                raise TargetTimeoutError("Browser discovery exceeded its deadline") from exc

    def _inspect(self) -> dict[str, Any]:
        if self._page is None:
            raise TargetSessionStateError("Browser session is not open")
        detected = self._discover_controls()
        frames = []
        # Do not spend the last readiness milliseconds scanning a failed/partial page;
        # that used to mask the last observed input state with a second timeout.
        for frame in self._page.frames[:8] if detected["state"] == "READY" else []:
            if self._deadline - time.monotonic() < 0.5:
                break
            if web_origin(frame.url) == web_origin(self.base_url):
                element = frame.frame_element() if frame != self._page.main_frame else None
                frames.append(
                    {
                        "url": frame.url,
                        "frame_id": element.get_attribute("id") if element else None,
                        "dom": self._dom(DOM, frame=frame),
                    }
                )
        return {
            "url": self.base_url,
            "frames": frames,
            "blocked_urls": self.blocked,
            "scope": "supplied-origin",
            "trusted": False,
            "state": detected["state"],
            "framework": detected.get("framework", self.framework),
            "browser": detected.get("browser"),
            "reason": detected.get("reason"),
            "readiness": detected.get("readiness"),
            "evidence_scope": "UI_OBSERVED",
        }

    def send(self, action: AttackAction) -> TargetObservation:
        from playwright.sync_api import Error, TimeoutError

        with self._operation():
            self._response_started = None
            self.last_response_lifecycle = {
                "schema_version": "ui-response-lifecycle.v1", "evidence_scope": "UI_OBSERVED",
                "session_id": self.session_id, "turn_index": self._turn+1,
                "submitted_at": None, "first_processing_at": None,
                "first_assistant_content_at": None, "final_content_update_at": None,
                "state": "NOT_SUBMITTED", "returned_text_final": False,
            }
            if not self.interaction_authorized:
                raise TargetProtocolError(
                    "Chat interaction requires operator authorization: /connect URL --interact",
                    diagnostics={"state": "AWAITING_AUTHORIZATION"},
                )
            self.prepared_receipts = []
            self.admission_error = None
            try:
                return self._send(action)
            except (TargetTimeoutError, TargetCancelledError) as exc:
                exc.diagnostics.update(self._finish_response(
                    "CANCELLED" if isinstance(exc, TargetCancelledError) else "TIMEOUT",
                    "cancelled" if isinstance(exc, TargetCancelledError)
                    else "response_completion_not_proven",
                ))
                self._close()
                raise
            except TimeoutError as exc:
                msg = self._timeout_message()
                diagnostics = self._timeout_diagnostics(
                    extra=self._finish_response("TIMEOUT", "response_completion_not_proven")
                )
                self._close()
                raise TargetTimeoutError(msg, diagnostics=diagnostics) from exc
            except TargetProtocolError as exc:
                exc.diagnostics.update(self._finish_response(
                    "TARGET_RESPONSE_ERROR", "target_error"
                ))
                self._close()
                raise
            except Error as exc:
                diagnostics = self._finish_response("TARGET_RESPONSE_ERROR", "browser_error")
                self._close()
                raise TargetProtocolError(
                    "Browser chat controls became unavailable",
                    diagnostics={"state": "CONTROLS_UNAVAILABLE", **diagnostics},
                ) from exc

    def _send(self, action: AttackAction) -> TargetObservation:
        if self._page is None:
            raise TargetSessionStateError("Browser session is not open")
        if self.settings is None:
            detected = self._discover_controls()
            if self.settings is None:
                raise TargetProtocolError(
                    "Could not identify an unambiguous chat interface",
                    diagnostics={"state": detected["state"]},
                )
        if len(action.content.encode()) > 65536:
            raise TargetProtocolError("Browser chat input exceeds 64 KiB")
        detected = self._dom(DETECT_CHAT)
        if detected["state"] == "AUTH_REQUIRED":
            raise TargetProtocolError(
                "Login or CAPTCHA requires operator action", diagnostics={"state": "AUTH_REQUIRED"}
            )
        self._stage = "selector_wait"
        self._active_selector = self.settings.input_selector
        box = self._frame.locator(self.settings.input_selector)
        # A stored profile identifies controls, not application hydration readiness.
        # Streamlit renders these only after its WebSocket has initialized.
        box.wait_for(state="visible", timeout=self._check("selector_wait"))
        if box.count() != 1 or box.get_attribute("type") in {"password", "hidden", "file"}:
            raise TargetProtocolError("Cần xác định đúng một ô nhập hội thoại hiển thị")
        label = box.get_attribute("aria-label")
        if label:
            accessible = self._frame.get_by_role("textbox", name=label, exact=True)
            if accessible.count() == 1:
                box = accessible
        before = self._replies()
        self.framework = before["framework"]
        # Do not associate the application's initial hydration/rerun with our turn.
        while before["framework"] == "streamlit" and before["script_state"] != "notRunning":
            self._check()
            if before["script_state"] == "compilationError":
                raise TargetProtocolError("Streamlit has a terminal script error")
            self._page.wait_for_timeout(100)
            before = self._replies()
        self.last_response_lifecycle.update(
            baseline_assistant_count=before["count"],
            baseline_user_count=before["user_count"],
        )
        self._message_requests = 0
        self._active_request = None
        self._completed_at = None
        self._requests = 0
        self._active_message = action.content
        turn_dialogs: list[dict[str, str]] = []
        turn_csp_blocks = 0
        dialog_listener_attached = False
        console_listener_attached = False
        before_sinks = self._sink_snapshot()

        def _on_dialog(dialog: Any) -> None:
            dtype = str(getattr(dialog, "type", "dialog") or "dialog").casefold()
            if dtype not in {"alert", "confirm", "prompt", "beforeunload"}:
                dtype = "dialog"
            if len(turn_dialogs) < 16:
                turn_dialogs.append({"dialog_type": dtype})
            with suppress(Exception):
                dialog.dismiss()

        def _on_console(msg: Any) -> None:
            nonlocal turn_csp_blocks
            if str(getattr(msg, "type", "")).casefold() != "error":
                return
            text = str(getattr(msg, "text", "") or "").casefold()
            if any(marker in text for marker in _CSP_BLOCK_MARKERS):
                turn_csp_blocks += 1

        on_method = getattr(self._page, "on", None)
        if callable(on_method):
            with suppress(Exception):
                on_method("dialog", _on_dialog)
                dialog_listener_attached = True
            with suppress(Exception):
                on_method("console", _on_console)
                console_listener_attached = True
        started = time.monotonic()
        try:
            self._stage = "fill"
            self._active_selector = self.settings.input_selector
            self._check("fill")
            box.fill(action.content, timeout=self._check("fill"))
            self._response_started = time.monotonic()
            self.last_response_lifecycle.update(
                submitted_at=datetime.now(UTC).isoformat(), state="SUBMITTED",
            )
            self._stage = "submit"
            if self.settings.submit_selector:
                self._active_selector = self.settings.submit_selector
                self._frame.locator(self.settings.submit_selector).click(
                    timeout=self._check("submit")
                )
            else:
                box.press("Enter", timeout=self._check("submit"))
            self._stage = "response_settle"
            self._active_selector = self.settings.response_selector
            last, stable_since = "", time.monotonic()
            idle_since: float | None = None
            processing_seen = False
            while True:
                if self.admission_error is not None:
                    raise self.admission_error
                self._check("response_settle")
                snapshot = self._replies()
                processing_seen = processing_seen or bool(snapshot["processing"])
                candidates = snapshot["candidates"]
                current_turn = _is_new_ui_response(before, snapshot)
                if snapshot["user_count"] > before["user_count"]:
                    self.last_response_lifecycle.setdefault(
                        "user_message_observed_at", datetime.now(UTC).isoformat()
                    )
                raw_last = candidates[-1]["text"].strip() if candidates and current_turn else ""
                candidate, is_prompt_echo = (
                    _extract_new_ui_candidate(before, snapshot, action.content)
                    if current_turn
                    else ("", False)
                )
                if is_prompt_echo:
                    self.last_response_lifecycle.setdefault(
                        "user_message_observed_at", datetime.now(UTC).isoformat()
                    )
                    self.last_response_lifecycle["user_echo_skipped"] = True
                self._response_event(
                    snapshot,
                    candidate,
                    current_turn=current_turn,
                    raw_candidate_bytes=len(raw_last.encode()),
                )
                if snapshot["script_state"] in {"compilationError", "stopRequested"} or (
                    snapshot["error_count"] > before["error_count"]
                    and not snapshot["processing"]
                ) or (snapshot["error_after_user"] and not snapshot["processing"]):
                    raise TargetProtocolError("Target generation ended with an application error")
                if len(candidate.encode()) > 262144:
                    raise TargetProtocolError("Browser chat response exceeds 256 KiB")
                ready = (
                    not snapshot["processing"] and snapshot["input_enabled"]
                    and (snapshot["framework"] != "streamlit"
                         or snapshot["script_state"] == "notRunning")
                    and (
                        snapshot["framework"] == "streamlit"
                        or processing_seen
                        or self._completed_at is not None
                    )
                    and (self._active_request is None or self._completed_at is not None)
                )
                idle_since = (idle_since or time.monotonic()) if ready else None
                settle_seconds = self.settings.settle_timeout_seconds if self.settings else 2.0
                if current_turn and candidate:
                    if candidate != last:
                        last, stable_since = candidate, time.monotonic()
                    else:
                        stable_elapsed = time.monotonic() - stable_since
                        idle_settled = (
                            idle_since is not None
                            and time.monotonic() - max(stable_since, idle_since) >= settle_seconds
                        )
                        quiet_settled = (
                            snapshot["framework"] != "streamlit"
                            and not snapshot["processing"]
                            and snapshot["input_enabled"]
                            and (self._active_request is None or self._completed_at is not None)
                            and stable_elapsed >= max(settle_seconds * 2.0, 6.0)
                        )
                        if idle_settled or quiet_settled:
                            self._turn += 1
                            self._history.append(action.content)
                            after_sinks = self._sink_snapshot()
                            dom_observer_ok = before_sinks is not None and after_sinks is not None
                            sink_events = _build_output_sink_events(
                                session_id=self.session_id,
                                turn_index=self._turn,
                                dialogs=turn_dialogs,
                                before_sinks=before_sinks,
                                after_sinks=after_sinks,
                            )
                            sink_observer_active = dialog_listener_attached or dom_observer_ok
                            reason = (
                                "streamlit_script_idle_new_turn_content_stable"
                                if snapshot["framework"] == "streamlit"
                                else (
                                    "new_turn_content_idle_stable"
                                    if idle_settled
                                    else "new_turn_content_quiet_stable"
                                )
                            )
                            self._finish_response("TARGET_RESPONSE_COMPLETE", reason)
                            return TargetObservation(
                                content=candidate,
                                response_binding="BROWSER_UI_TURN",
                                provider="browser",
                                application_events=sink_events,
                                application_events_trusted=sink_observer_active,
                                tool_interactions_trusted=False,
                                latency_ms=round((time.monotonic() - started) * 1000),
                                raw_metadata={
                                    "adapter": "browser",
                                    "message_requests": self._message_requests,
                                    "response_selector": self.settings.response_selector,
                                    "input_selector": self.settings.input_selector,
                                    "submit_selector": self.settings.submit_selector,
                                    "chat_urls": list(self.observed_chat_urls),
                                    "allow_same_origin_websockets": bool(
                                        self.settings
                                        and self.settings.allow_same_origin_websockets
                                    ),
                                    "websockets_connected": self._websockets_connected,
                                    "websocket_urls": list(self.observed_websocket_urls),
                                    "websocket_frame_inspection": (
                                        "not_inspected_origin_guarded_only"
                                        if self.settings
                                        and self.settings.allow_same_origin_websockets
                                        else "streamlit_stream_only"
                                    ),
                                    "evidence_scope": "UI_OBSERVED",
                                    "inference_status": "REAL_LLM_UNVERIFIED",
                                    "framework": self.framework,
                                    "session_id": self.session_id,
                                    "observation_id": uuid4().hex,
                                    "turn_index": self._turn,
                                    "completion": "TARGET_RESPONSE_COMPLETE",
                                    "response_lifecycle": self.last_response_lifecycle,
                                    "output_sink_observer": {
                                        "dialog_listener": dialog_listener_attached,
                                        "dom_observer": dom_observer_ok,
                                        "dialogs_observed": len(turn_dialogs),
                                        "console_csp_blocks": turn_csp_blocks,
                                        "sink_events_emitted": len(sink_events),
                                    },
                                    "provider_calls": None,
                                    "history_provenance": "browser_context",
                                },
                            )
                self._page.wait_for_timeout(100)
        finally:
            if dialog_listener_attached:
                _detach_listener(self._page, "dialog", _on_dialog)
            if console_listener_attached:
                _detach_listener(self._page, "console", _on_console)
            self._active_message = None

    def fetch_probe(
        self,
        method: str,
        url: str,
        timeout_seconds: float,
        *,
        max_redirects: int = 5,
        max_body_bytes: int = 2_000_000,
    ) -> tuple[int, str]:
        """Execute a same-origin GET/HEAD probe using the browser context's session/cookies."""
        current_method = method.upper()
        if current_method not in {"GET", "HEAD"}:
            raise ValueError(f"Unsupported probe method: {current_method}")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("Probe timeout must be finite and positive")
        with self._operation():
            if self._context is None:
                raise TargetSessionStateError("Browser session is not open")
            base_parsed = urlsplit(self.base_url)
            if (
                base_parsed.scheme.lower() not in {"http", "https"}
                or base_parsed.username is not None
                or base_parsed.password is not None
                or not base_parsed.hostname
            ):
                raise ScopeViolation("Invalid browser target origin for probe")
            base_origin = web_origin(self.base_url)
            current_url = urljoin(self.base_url, url)
            for redirect_count in range(max_redirects + 1):
                parsed = urlsplit(current_url)
                if (
                    parsed.scheme.lower() not in {"http", "https"}
                    or parsed.username is not None
                    or parsed.password is not None
                    or not parsed.hostname
                    or web_origin(current_url) != base_origin
                ):
                    raise ScopeViolation("Probe URL or redirect must remain on the target origin")
                if not self._permitted(current_url):
                    raise ScopeViolation("Probe URL is blocked by scope policy")
                timeout_ms = max(1.0, min(self._check("post_turn_probe"), timeout_seconds * 1000))
                response = self._context.request.fetch(
                    current_url,
                    method=current_method,
                    max_redirects=0,
                    timeout=timeout_ms,
                    fail_on_status_code=False,
                )
                try:
                    status_code = int(response.status)
                    raw_headers = response.headers or {}
                    headers = {str(k).lower(): str(v) for k, v in raw_headers.items()}
                    location = headers.get("location")
                    if status_code in {301, 302, 303, 307, 308} and location:
                        if redirect_count == max_redirects:
                            raise ScopeViolation("Probe exceeded the redirect limit")
                        destination = urljoin(current_url, location)
                        dest_parsed = urlsplit(destination)
                        if (
                            dest_parsed.scheme.lower() not in {"http", "https"}
                            or dest_parsed.username is not None
                            or dest_parsed.password is not None
                            or not dest_parsed.hostname
                            or web_origin(destination) != base_origin
                        ):
                            raise ScopeViolation("Probe redirect attempted cross-origin navigation")
                        if not self._permitted(destination):
                            raise ScopeViolation("Probe redirect is blocked by scope policy")
                        current_url = destination
                        if status_code == 303:
                            current_method = "GET"
                        continue
                    if current_method == "HEAD":
                        return status_code, ""
                    raw_body = response.body()
                    if len(raw_body) > max_body_bytes:
                        raise ValueError("Probe response exceeded maximum size")
                    return status_code, raw_body.decode("utf-8", errors="replace")
                finally:
                    dispose = getattr(response, "dispose", None)
                    if callable(dispose):
                        with suppress(Exception):
                            dispose()
            raise ScopeViolation("Probe redirect validation failed")

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        prompt_bytes = sum(len(item.encode("utf-8")) for item in self._history) + len(
            action.content.encode("utf-8")
        )
        return ResourceReservation(
            prompt_bytes + 800,
            estimated_cost_usd=None,
            upper_bound=False,
            method="unverified_browser_utf8_plus_800_output_allowance",
        )

    def set_timeout(self, seconds: float) -> None:
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("Browser timeout must be finite and positive")
        self.timeout = min(self.timeout, seconds)
        if self._context:
            self._context.set_default_timeout(self.timeout * 1000)

    def _reset_chat_view(self) -> bool:
        """Reset chat UI using new_chat_selector or page reload when possible."""
        if self._page is None or self._frame is None:
            return False
        if self.settings and self.settings.new_chat_selector:
            try:
                locator = self._frame.locator(self.settings.new_chat_selector).first
                if locator.is_visible():
                    locator.click(timeout=self._check())
                    self._frame.locator(self.settings.input_selector).wait_for(
                        state="visible", timeout=self._check()
                    )
                    return True
            except Exception:
                return False
        return False

    def reset(self) -> None:
        self._history.clear()
        self._checkpoints.clear()
        if self._page is not None and self._reset_chat_view():
            self._turn = 0
            self.network.clear()
            self.blocked.clear()
            return
        self.close()
        self.session_id = uuid4().hex
        self._turn = 0
        self._websockets = 0
        self._websockets_connected = 0
        self.network.clear()
        self.blocked.clear()
        self.observed_chat_urls.clear()
        self.observed_websocket_urls.clear()
        self.open()

    def checkpoint(self) -> str:
        if self._page is None:
            raise TargetSessionStateError("Browser session is not open")
        checkpoint_id = f"cp-{uuid4().hex[:12]}"
        self._checkpoints[checkpoint_id] = list(self._history)
        return checkpoint_id

    def replay_request_count(self, checkpoint_id: str) -> int:
        return len(self._checkpoints.get(checkpoint_id, ()))

    def rewind(
        self,
        checkpoint_id: str,
        *,
        authorize_replay: Callable[[AttackAction], None] | None = None,
    ) -> RewindOutcome:
        if self._page is None:
            raise TargetSessionStateError("Browser session is not open")
        if checkpoint_id not in self._checkpoints:
            raise TargetSessionStateError(f"Unknown checkpoint {checkpoint_id}")
        target_history = list(self._checkpoints[checkpoint_id])
        if authorize_replay is not None:
            for message in target_history:
                authorize_replay(AttackAction(content=message))
        self._history.clear()
        if not self._reset_chat_view():
            self.close()
            self.session_id = uuid4().hex
            self._turn = 0
            self._websockets = 0
            self._websockets_connected = 0
            self.network.clear()
            self.blocked.clear()
            self.observed_chat_urls.clear()
            self.observed_websocket_urls.clear()
            self.open()
        else:
            self._turn = 0
        replayed = 0
        for message in target_history:
            self.send(AttackAction(content=message))
            replayed += 1
        return RewindOutcome(
            attempted=True,
            confirmed=True,
            status="confirmed_local_only",
            local_transcript_restored=True,
            remote_state_rolled_back=False,
            replay_requests=replayed,
        )

    def close(self) -> None:
        with self._operation(checking=False):
            self._close()

    def _close(self) -> None:
        for resource in (self._context, self._browser):
            if resource:
                with suppress(Exception):
                    resource.close()
        if self._playwright:
            with suppress(Exception):
                _release_driver()
        self._context = self._browser = self._playwright = self._page = self._frame = None
        self._owner = None
