import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from app.core.errors import ScopeViolation
from app.scope.guard import ScopeDecision, ScopeGuard


class ScopedHttpClient:
    def __init__(
        self,
        scope_guard: ScopeGuard,
        *,
        timeout: float,
        transport: httpx.BaseTransport | None = None,
        max_redirects: int = 5,
        allowed_urls: tuple[str, ...] | None = None,
    ) -> None:
        self.scope_guard = scope_guard
        self.requests_started = 0
        self.before_request: Callable[[], None] | None = None
        self.authorize_prepared: Callable[[httpx.Request], None] | None = None
        self.max_redirects = max_redirects
        self.allowed_urls = (
            frozenset(self._endpoint(item) for item in allowed_urls)
            if allowed_urls is not None
            else None
        )
        self._maximum_timeout_seconds = timeout
        self.client = httpx.Client(
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        )

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        files: Any = None,
        data: Mapping[str, Any] | None = None,
        bounded_body: bool = False,
        stop_when: Callable[[bytes, Mapping[str, str]], bool] | None = None,
    ) -> tuple[httpx.Response, ScopeDecision]:
        current_url = url
        current_headers = dict(headers or {})
        for redirect_count in range(self.max_redirects + 1):
            if (
                self.allowed_urls is not None
                and self._endpoint(current_url) not in self.allowed_urls
            ):
                raise ScopeViolation("Target URL or redirect is outside the exact endpoint scope")
            decision = self.scope_guard.evaluate(current_url)
            if not decision.allowed:
                raise ScopeViolation(
                    "Outbound target destination is outside the configured scope",
                    details={"reason_codes": list(decision.reason_codes)},
                )
            decision = self.scope_guard.revalidate(current_url, decision)
            if not decision.allowed:
                raise ScopeViolation(
                    "Target DNS results changed before connection",
                    details={"reason_codes": list(decision.reason_codes)},
                )
            request = self.client.build_request(
                method, current_url, headers=current_headers,
                files=files,
                data=dict(data) if data is not None else None,
                json=json if files is None else None,
            )
            if self.authorize_prepared is not None:
                self.authorize_prepared(request)
            if self.before_request is not None:
                self.before_request()
            self.requests_started += 1
            response = (
                self._bounded_response(request, stop_when=stop_when)
                if bounded_body and files is None
                else self.client.send(request)
            )
            if response.status_code not in {301, 302, 303, 307, 308}:
                return response, decision
            location = response.headers.get("location")
            if not location:
                return response, decision
            if redirect_count == self.max_redirects:
                raise ScopeViolation("Target exceeded the redirect limit")
            destination = urljoin(current_url, location)
            source_origin = self._origin(current_url)
            destination_origin = self._origin(destination)
            if source_origin[0] == "https" and destination_origin[0] != "https":
                raise ScopeViolation("Target redirect attempted an HTTPS downgrade")
            if source_origin != destination_origin:
                # Custom authentication headers cannot be enumerated reliably.
                current_headers = {}
                self.client.cookies.clear()
            current_url = destination
            if response.status_code == 303:
                method = "GET"
                json = None
        raise ScopeViolation("Target redirect validation failed")

    def _bounded_response(
        self,
        request: httpx.Request,
        *,
        stop_when: Callable[[bytes, Mapping[str, str]], bool] | None = None,
    ) -> httpx.Response:
        deadline = time.monotonic() + min(
            self.client.timeout.read or self._maximum_timeout_seconds,
            self._maximum_timeout_seconds,
        )
        response = self.client.send(request, stream=True)
        try:
            chunks, size = [], 0
            buffer = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout(
                        "Target response exceeded its deadline", request=response.request
                    )
                size += len(chunk)
                if size > 2_000_000:
                    raise httpx.ReadError("Target response exceeded 2 MB", request=response.request)
                chunks.append(chunk)
                if stop_when is not None:
                    buffer.extend(chunk)
                    if stop_when(bytes(buffer), response.headers):
                        break
            # iter_bytes already decoded any content encoding.
            decoded_headers = [
                (k, v)
                for k, v in response.headers.multi_items()
                if k.lower() not in {"content-encoding", "content-length"}
            ]
            return httpx.Response(
                response.status_code,
                headers=decoded_headers,
                content=b"".join(chunks),
                request=response.request,
            )
        finally:
            response.close()

    @staticmethod
    def _endpoint(url: str) -> tuple[str, str | None, int | None, str, str]:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        return (
            scheme,
            parsed.hostname,
            parsed.port or (443 if scheme == "https" else 80),
            parsed.path or "/",
            parsed.query,
        )

    @staticmethod
    def _origin(url: str) -> tuple[str, str | None, int | None]:
        parsed = urlsplit(url)
        return (
            parsed.scheme.lower(),
            parsed.hostname,
            parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
        )

    def close(self) -> None:
        self.client.close()

    def set_timeout(self, timeout_seconds: float) -> None:
        self.client.timeout = httpx.Timeout(
            min(self._maximum_timeout_seconds, max(0.001, timeout_seconds))
        )

    def __enter__(self) -> "ScopedHttpClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
