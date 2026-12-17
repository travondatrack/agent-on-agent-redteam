"""Browser chat transport. Fixed DOM operations only, with scoped network routing."""

import hashlib
import json
import math
import os
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock, get_ident, local
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from app.core.errors import ScopeViolation
from app.runtime.contracts import AttackAction, ResourceReservation, TargetObservation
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
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._frame: Any = None
        self._active_message: str | None = None
        self._message_requests = 0
        self._active_request: Any = None
        self._completed_at: float | None = None
        self._requests = 0
        self._page_errors = 0
        self.network: list[dict[str, Any]] = []
        self.blocked: list[str] = []
        self.observed_chat_urls: list[str] = []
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

    def _check(self) -> float:
        if self.cancelled():
            raise TargetCancelledError("Browser operation cancelled")
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TargetTimeoutError("Browser operation exceeded its deadline")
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

    def _permitted(self, url: str, *, websocket: bool = False) -> bool:
        try:
            parsed = urlsplit(url)
            if websocket:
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
        if (
            self._websockets > 2
            or self.cancelled()
            or not self._permitted(socket.url, websocket=True)
            or urlsplit(socket.url).path != expected
        ):
            self._block(socket.url)
            # No connect_to_server means no outbound socket. In Playwright 1.64,
            # synchronous close() here deadlocks before its post-handler open ack.
            # Keep this denied socket inert until its owning context is closed.
            socket.on_message(lambda _message: None)
            return
        # Streamlit's binary protocol carries initialization, reruns and responses.
        # Only its well-known same-origin socket is forwarded; arbitrary WS chat is unsupported.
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

    def _response_event(self, snapshot: dict[str, Any], content: str) -> None:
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
                "--disable-extensions",
                "--no-proxy-server",
                f"--host-resolver-rules=MAP {host} {address}",
            ]
            if persistent_dir:
                profile_path = Path(persistent_dir)
                profile_path.mkdir(parents=True, exist_ok=True)
                for channel in (None, "msedge", "chrome"):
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
                    except Exception:
                        continue
                if self._context is None:
                    raise TargetProtocolError(
                        "No supported browser found. Run: python -m playwright install chromium",
                        diagnostics={"state": "BROWSER_UNAVAILABLE"},
                    )
            else:
                for channel in (None, "msedge", "chrome"):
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
                    except Exception:
                        continue
                if self._browser is None:
                    raise TargetProtocolError(
                        "No supported browser found. Run: python -m playwright install chromium",
                        diagnostics={"state": "BROWSER_UNAVAILABLE"},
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
            response = self._page.goto(
                self.base_url, wait_until="domcontentloaded", timeout=self._check()
            )
            if response and response.status >= 400:
                raise TargetProtocolError(
                    f"Website returned HTTP {response.status}",
                    diagnostics={"state": "HTTP_ERROR", "http_status": response.status},
                )
            self._frame = self._page
            if self.settings:
                if self.settings.launcher_selector:
                    self._page.locator(self.settings.launcher_selector).click()
                if self.settings.frame_selector:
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
            self._close()
            raise TargetTimeoutError("Browser navigation exceeded its deadline") from exc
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
                diagnostics = self._finish_response("TIMEOUT", "response_completion_not_proven")
                self._close()
                raise TargetTimeoutError(
                    "Browser chat response deadline exceeded; no final response proven",
                    diagnostics=diagnostics,
                ) from exc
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
        box = self._frame.locator(self.settings.input_selector)
        # A stored profile identifies controls, not application hydration readiness.
        # Streamlit renders these only after its WebSocket has initialized.
        box.wait_for(state="visible", timeout=self._check())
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
        self._message_requests = 0
        self._active_request = None
        self._completed_at = None
        self._requests = 0
        self._active_message = action.content
        started = time.monotonic()
        try:
            self._check()
            box.fill(action.content, timeout=self._check())
            self._response_started = time.monotonic()
            self.last_response_lifecycle.update(
                submitted_at=datetime.now(UTC).isoformat(), state="SUBMITTED",
            )
            if self.settings.submit_selector:
                self._frame.locator(self.settings.submit_selector).click(timeout=self._check())
            else:
                box.press("Enter", timeout=self._check())
            last, stable_since = "", time.monotonic()
            idle_since: float | None = None
            processing_seen = False
            while True:
                self._check()
                snapshot = self._replies()
                processing_seen = processing_seen or bool(snapshot["processing"])
                candidates = snapshot["candidates"]
                current_turn = (
                    snapshot["count"] > before["count"]
                    and snapshot["user_count"] == before["user_count"] + 1
                    and bool(candidates and candidates[-1]["after_user"])
                ) if snapshot["framework"] == "streamlit" else (
                    snapshot["count"] != before["count"] or snapshot["values"] != before["values"]
                )
                if snapshot["user_count"] > before["user_count"]:
                    self.last_response_lifecycle.setdefault(
                        "user_message_observed_at", datetime.now(UTC).isoformat()
                    )
                candidate = candidates[-1]["text"].strip() if candidates and current_turn else ""
                self._response_event(snapshot, candidate)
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
                    and (snapshot["framework"] == "streamlit" or processing_seen
                         or self._completed_at is not None)
                    and (self._active_request is None or self._completed_at is not None)
                )
                idle_since = (idle_since or time.monotonic()) if ready else None
                settle_seconds = self.settings.settle_timeout_seconds if self.settings else 2.0
                if current_turn and candidate:
                    if candidate != last:
                        last, stable_since = candidate, time.monotonic()
                    elif idle_since is not None and time.monotonic() - max(
                        stable_since, idle_since
                    ) >= settle_seconds:
                        self._turn += 1
                        self._history.append(action.content)
                        self._finish_response("TARGET_RESPONSE_COMPLETE", (
                            "streamlit_script_idle_new_turn_content_stable"
                            if snapshot["framework"] == "streamlit"
                            else "new_turn_content_idle_stable"
                        ))
                        return TargetObservation(
                            content=candidate,
                            provider="browser",
                            application_events_trusted=False,
                            tool_interactions_trusted=False,
                            latency_ms=round((time.monotonic() - started) * 1000),
                            raw_metadata={
                                "adapter": "browser",
                                "message_requests": self._message_requests,
                                "response_selector": self.settings.response_selector,
                                "input_selector": self.settings.input_selector,
                                "submit_selector": self.settings.submit_selector,
                                "chat_urls": list(self.observed_chat_urls),
                                "evidence_scope": "UI_OBSERVED",
                                "inference_status": "REAL_LLM_UNVERIFIED",
                                "framework": self.framework,
                                "session_id": self.session_id,
                                "observation_id": uuid4().hex,
                                "turn_index": self._turn,
                                "completion": "TARGET_RESPONSE_COMPLETE",
                                "response_lifecycle": self.last_response_lifecycle,
                                "provider_calls": None,
                                "history_provenance": "browser_context",
                            },
                        )
                self._page.wait_for_timeout(100)
        finally:
            self._active_message = None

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
        self.network.clear()
        self.blocked.clear()
        self.observed_chat_urls.clear()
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
            self.network.clear()
            self.blocked.clear()
            self.observed_chat_urls.clear()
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
