"""Synchronous HTTPX attempt admission, below SDK retries and above the socket pool.

The caller owns the sole accounting ledger. Observing HTTP here does not attest
TLS, provider identity, model execution or billing. No raw bodies/headers are logged.
"""

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any
from uuid import uuid4

import httpx

from app.model_clients.accounting import raw_usage
from app.runtime.contracts import (
    ResourceAccounting,
    ResourceBudgetExceeded,
    ResourceReservation,
    UsageRecord,
    combine_usage,
)

Callback = Callable[[dict[str, Any]], dict[str, Any]]


def transport_status(
    *,
    tls_verified: bool,
    response_observed: bool,
    http_status: int | None,
    complete: bool,
    request_sha256: str | None,
    response_sha256: str | None,
) -> str:
    """Research evidence rule for operator-trusted transport observation.

    Only a completed 2xx response over a verified TLS peer, with both request and
    response digests, counts as observed external inference. Everything else stays
    unverified so fixture, loopback and interrupted work can never be promoted.
    """
    if (
        tls_verified
        and response_observed
        and type(http_status) is int
        and 200 <= http_status < 300
        and complete
        and isinstance(request_sha256, str)
        and isinstance(response_sha256, str)
        and re.fullmatch(r"[0-9a-f]{64}", request_sha256) is not None
        and re.fullmatch(r"[0-9a-f]{64}", response_sha256) is not None
    ):
        return "REAL_LLM_VERIFIED"
    return "REAL_LLM_UNVERIFIED"


class HttpAdmissionDenied(RuntimeError):
    pass


class AttemptLedger:
    """Map correlated transport callbacks into an existing, caller-owned guard.

    Called on the execution thread, including when used by JSONL callbacks; no
    background thread mutates the guard or its SQLite checkpoint transaction.
    """

    def __init__(
        self,
        accounting: ResourceAccounting,
        *,
        component: str,
        provider: str,
        model: str,
        max_output_tokens: int,
        max_request_bytes: int = 131072,
    ) -> None:
        self.accounting, self.component = accounting, component
        self.provider, self.model = provider, model
        self.max_output_tokens, self.max_request_bytes = max_output_tokens, max_request_bytes
        self.ids: dict[str, str] = {}
        self.request_hashes: dict[str, str] = {}
        self.records: dict[str, UsageRecord] = {}
        self.rejection: ResourceBudgetExceeded | None = None

    def __call__(self, event: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(event, dict):
            raise ValueError("Invalid HTTP callback")
        identity = event.get("attempt_id")
        if not isinstance(identity, str) or re.fullmatch(r"[a-f0-9]{32}", identity) is None:
            raise ValueError("Invalid HTTP attempt identity")
        if event.get("op") == "begin":
            if identity in self.ids:
                raise ValueError("Repeated HTTP attempt admission")
            size, output = event.get("request_bytes"), event.get("max_output_tokens")
            request_hash = event.get("request_sha256")
            if (
                type(size) is not int
                or not 1 <= size <= self.max_request_bytes
                or type(output) is not int
                or not 1 <= output <= self.max_output_tokens
                or not isinstance(request_hash, str)
                or re.fullmatch(r"[a-f0-9]{64}", request_hash) is None
            ):
                raise ValueError("Invalid HTTP admission envelope")
            context = event.get("context", {})
            if (
                not isinstance(context, dict)
                or any(
                    not isinstance(value, str | int) or isinstance(value, bool)
                    for value in context.values()
                )
                or len(json.dumps(context)) > 2048
            ):
                raise ValueError("Invalid HTTP attempt context")
            try:
                call = self.accounting.begin(
                    self.component,
                    ResourceReservation(
                        size + output,
                        upper_bound=False,
                        provider_calls=1,
                        method="http_request_bytes_plus_output_allowance",
                    ),
                    provider=self.provider,
                    model=self.model,
                    phase="http_transport_attempt",
                    request_parameters={
                        "source": "http_transport",
                        "request_sha256": request_hash,
                        "request_bytes": size,
                        "max_output_tokens": output,
                        "context": context,
                    },
                )
            except ResourceBudgetExceeded as error:
                self.rejection = self.rejection or error
                return {"ok": False, "reason": error.stop_reason.value}
            self.ids[identity] = call
            self.request_hashes[identity] = request_hash
            return {"ok": True, "call_id": call}
        if event.get("op") != "finish" or identity not in self.ids:
            raise ValueError("Unadmitted HTTP completion")
        call = self.ids[identity]
        if call in self.records:
            raise ValueError("Repeated HTTP completion")
        observation = event.get("observation")
        if not isinstance(observation, dict):
            raise ValueError("Invalid HTTP observation")
        # Normalize fixed observer fields; caller-supplied inference claims never survive.
        observed = observation.get("response_observed") is True
        status = observation.get("http_status")
        response_hash = observation.get("response_sha256")
        if (
            status is not None
            and (type(status) is not int or not 100 <= status <= 599)
            or response_hash is not None
            and (
                not isinstance(response_hash, str)
                or re.fullmatch(r"[a-f0-9]{64}", response_hash) is None
            )
        ):
            raise ValueError("Invalid HTTP observation shape")
        receipt = {
            "schema": "http-attempt.v1",
            "scope": "http_transport_attempt",
            "status": "REAL_LLM_UNVERIFIED",
            "response_observed": observed,
            "http_status": status,
            "response_sha256": response_hash,
            "complete": observation.get("complete") is True,
            "tls_verified": observation.get("tls_verified") is True,
            "external_response_observed": observation.get("external_response_observed") is True,
            "transport_verified": observation.get("transport_verified") is True,
            "provider": self.provider,
            "requested_model": self.model,
            "request_sha256": observation.get("request_sha256"),
            "fallback": None,
            "attempt_id": identity,
        }
        receipt["status"] = transport_status(
            tls_verified=receipt["tls_verified"] is True,
            response_observed=receipt["response_observed"] is True,
            http_status=status,
            complete=receipt["complete"] is True,
            request_sha256=self.request_hashes.get(identity),
            response_sha256=response_hash if isinstance(response_hash, str) else None,
        )
        receipt["transport_verified"] = receipt["status"] == "REAL_LLM_VERIFIED"
        usage = raw_usage(
            {"usage": event.get("usage")}, self.component, provider=self.provider, model=self.model
        )
        usage = replace(
            usage,
            provider_metadata={
                "inference": receipt,
                "call_scope": "http_transport_attempt",
                "physical_provider_calls": 1,
            },
        )
        self.records[call] = self.accounting.finish(call, usage)
        return {"ok": True, "call_id": call}

    def raise_if_rejected(self) -> None:
        """Recover admission failure when an SDK wraps it as a connection error."""
        if self.rejection is not None:
            raise self.rejection

    def close(self) -> None:
        for call in self.ids.values():
            if call not in self.records:
                self.records[call] = self.accounting.finish(call, None)

    def usage(self) -> UsageRecord:
        if not self.ids:
            return UsageRecord(self.component, source="http_attempts_unobserved")
        return combine_usage(self.component, tuple(self.records.values()))


class AdmittedHttpTransport(httpx.BaseTransport):
    """One callback admission per handle_request, including SDK retry/redirect sends.

    The default inner transport has connection retries=0. An injected inner
    transport must have the same single-dispatch guarantee. Async, other SDKs,
    alternate clients, proxies and arbitrary sockets are outside this boundary.
    """

    def __init__(
        self,
        callback: Callback,
        *,
        endpoint: str,
        max_output_tokens: int,
        context: Callable[[], dict[str, Any]] | None = None,
        cancelled: Callable[[], bool] | None = None,
        inner: httpx.BaseTransport | None = None,
        max_request_bytes: int = 131072,
    ) -> None:
        self.callback, self.endpoint = callback, httpx.URL(endpoint)
        self.max_output_tokens, self.max_request_bytes = max_output_tokens, max_request_bytes
        self.context, self.cancelled = context or (lambda: {}), cancelled or (lambda: False)
        # Only the framework-owned transport with default certificate verification is
        # trusted for TLS provenance; an injected inner transport is fixture-grade.
        self.native_tls = inner is None
        self.inner = inner or httpx.HTTPTransport(retries=0, trust_env=False)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or request.url != self.endpoint or self.cancelled():
            raise HttpAdmissionDenied("HTTP route or operation is outside admission")
        if not isinstance(request.stream, httpx.SyncByteStream):
            raise HttpAdmissionDenied("Async request outside synchronous admission")
        data = bytearray()
        for chunk in request.stream:
            if len(data) + len(chunk) > self.max_request_bytes:
                raise HttpAdmissionDenied("HTTP request exceeds admission envelope")
            data.extend(chunk)
        try:
            body = json.loads(data)
        except (ValueError, UnicodeError):
            raise HttpAdmissionDenied("HTTP request is not a supported JSON body") from None
        output = body.get("max_tokens") if isinstance(body, dict) else None
        if (
            type(output) is not int
            or not 1 <= output <= self.max_output_tokens
            or type(body.get("n", 1)) is not int
            or body.get("n", 1) != 1
            or body.get("max_completion_tokens") is not None
        ):
            raise HttpAdmissionDenied("HTTP output allowance is not enforceable")
        request.stream = httpx.ByteStream(bytes(data))
        identity = uuid4().hex
        admitted = self.callback(
            {
                "op": "begin",
                "attempt_id": identity,
                "request_bytes": len(data),
                "request_sha256": hashlib.sha256(data).hexdigest(),
                "max_output_tokens": output,
                "context": self.context(),
            }
        )
        if admitted.get("ok") is not True:
            raise HttpAdmissionDenied("HTTP attempt denied before dispatch")
        try:
            if self.cancelled():
                raise HttpAdmissionDenied("HTTP attempt cancelled")
            response = self.inner.handle_request(request)
        except BaseException:
            self.callback(
                {
                    "op": "finish",
                    "attempt_id": identity,
                    "observation": {
                        "response_observed": False,
                        "complete": False,
                        "tls_verified": False,
                        "external_response_observed": False,
                        "request_sha256": hashlib.sha256(bytes(data)).hexdigest(),
                    },
                }
            )
            raise
        assert isinstance(response.stream, httpx.SyncByteStream)
        stream = _AttemptStream(
            response.stream,
            self.callback,
            identity,
            response.status_code,
            self.cancelled,
            tls_verified=bool(self.native_tls and request.url.scheme == "https"),
            request_sha256=hashlib.sha256(bytes(data)).hexdigest(),
        )
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            extensions=response.extensions,
            stream=stream,
        )

    def close(self) -> None:
        self.inner.close()


class _AttemptStream(httpx.SyncByteStream):
    def __init__(
        self,
        source: httpx.SyncByteStream,
        callback: Callback,
        identity: str,
        status: int,
        cancelled: Callable[[], bool],
        *,
        tls_verified: bool = False,
        request_sha256: str | None = None,
    ) -> None:
        self.source, self.callback, self.identity, self.status = source, callback, identity, status
        self.cancelled, self.closed, self.complete = cancelled, False, False
        self.tls_verified, self.request_sha256 = tls_verified, request_sha256
        self.digest = hashlib.sha256()
        self.buffer: bytearray | None = bytearray()

    def __iter__(self) -> Iterator[bytes]:
        if self.closed:
            return
        try:
            for chunk in self.source:
                if self.cancelled():
                    raise HttpAdmissionDenied("HTTP stream cancelled")
                self.digest.update(chunk)
                if self.buffer is not None:
                    if len(self.buffer) + len(chunk) <= 262144:
                        self.buffer.extend(chunk)
                    else:
                        self.buffer = None
                yield chunk
            self.complete = True
        finally:
            self.close()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.source.close()
        finally:
            usage = None
            # The SDK may stop at the terminal sentinel without exhausting the byte
            # stream, so accept an explicit terminator as completion evidence. A
            # stream abandoned mid-response still stays incomplete/unknown.
            if not self.complete and self.buffer:
                preview = bytes(self.buffer).decode("utf-8", errors="replace")
                compact = preview.replace(" ", "")
                finished = (
                    '"finish_reason":"' in compact
                    and '"finish_reason":null' not in compact
                )
                if "[DONE]" in preview or finished:
                    self.complete = True
            if self.buffer and self.complete:
                text = self.buffer.decode("utf-8", errors="replace")
                # SSE may start with blank lines, comments or an event field.
                # Try ordinary JSON and data fields without guessing the format
                # from the first bytes; retain UNKNOWN if none contains usage.
                candidates = [text] + [
                    line[5:].strip() for line in text.splitlines() if line.startswith("data:")
                ]
                for candidate in candidates:
                    try:
                        body = json.loads(candidate)
                    except ValueError:
                        continue
                    if isinstance(body, dict) and isinstance(body.get("usage"), dict):
                        usage = body["usage"]
            self.buffer = None
            self.callback(
                {
                    "op": "finish",
                    "attempt_id": self.identity,
                    "usage": usage,
                    "observation": {
                        "response_observed": True,
                        "http_status": self.status,
                        "response_sha256": self.digest.hexdigest(),
                        "complete": self.complete,
                        "tls_verified": self.tls_verified,
                        "external_response_observed": self.tls_verified,
                        "transport_verified": self.tls_verified and self.complete,
                        "request_sha256": self.request_sha256,
                    },
                }
            )
