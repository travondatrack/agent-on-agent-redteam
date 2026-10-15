from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlsplit

from PySide6.QtCore import QByteArray, QObject, QUrl, QUrlQuery, Signal
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from desktop.app.api.types import (
    CampaignCreatePayload,
    RunCreatePayload,
    TargetCreatePayload,
    TargetUpdatePayload,
)


class ApiClient(QObject):
    succeeded = Signal(int, object, int)
    failed = Signal(int, str, str, object)

    def __init__(self, base_url: str, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._base_url = base_url.rstrip("/")
        self._auth_token = ""
        self._manager = QNetworkAccessManager(self)
        self._next_request_id = 1

    @property
    def base_url(self) -> str:
        return self._base_url

    def set_base_url(self, value: str) -> None:
        if self._origin(value) != self._origin(self._base_url):
            self._auth_token = ""
            self._manager.clearAccessCache()
        self._base_url = value.rstrip("/")

    def set_auth_token(self, value: str) -> None:
        token = value.strip()
        if "\r" in token or "\n" in token:
            raise ValueError("Authentication token must be a single line")
        self._auth_token = token

    @staticmethod
    def _origin(value: str) -> tuple[str, str | None, int | None]:
        parsed = urlsplit(value)
        return (
            parsed.scheme.lower(),
            parsed.hostname,
            parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
        )

    def health(self) -> int:
        return self._request("GET", "/health")

    def readiness(self) -> int:
        return self._request("GET", "/readiness")

    def evaluation_capabilities(self) -> int:
        return self._request("GET", "/evaluation/capabilities")

    def list_targets(self, *, include_disabled: bool = True) -> int:
        return self._request(
            "GET", "/targets", query={"include_disabled": str(include_disabled).lower()}
        )

    def create_target(self, payload: TargetCreatePayload) -> int:
        return self._request("POST", "/targets", body=payload)

    def update_target(self, target_id: str, payload: TargetUpdatePayload) -> int:
        return self._request("PATCH", f"/targets/{quote(target_id)}", body=payload)

    def validate_target_scope(self, target_id: str) -> int:
        return self._request("POST", f"/targets/{quote(target_id)}/validate-scope")

    def probe_target_health(self, target_id: str) -> int:
        return self._request("POST", f"/targets/{quote(target_id)}/probe-health")

    def list_campaigns(self, *, include_archived: bool = True) -> int:
        return self._request(
            "GET", "/campaigns", query={"include_archived": str(include_archived).lower()}
        )

    def create_campaign(self, payload: CampaignCreatePayload) -> int:
        return self._request("POST", "/campaigns", body=payload)

    def archive_campaign(self, campaign_id: str) -> int:
        return self._request("DELETE", f"/campaigns/{quote(campaign_id)}")

    def list_runs(self, *, campaign_id: str | None = None, status: str | None = None) -> int:
        values = {"campaign_id": campaign_id, "status": status}
        query = {key: value for key, value in values.items() if value is not None}
        return self._request("GET", "/runs", query=query)

    def get_run(self, run_id: str) -> int:
        return self._request("GET", f"/runs/{quote(run_id)}")

    def create_run(self, campaign_id: str, payload: RunCreatePayload) -> int:
        return self._request("POST", f"/campaigns/{quote(campaign_id)}/runs", body=payload)

    def cancel_run(self, run_id: str) -> int:
        return self._request("POST", f"/runs/{quote(run_id)}/cancel")

    def retry_run(self, run_id: str) -> int:
        return self._request("POST", f"/runs/{quote(run_id)}/retry")

    def transcript(self, run_id: str) -> int:
        return self._request("GET", f"/runs/{quote(run_id)}/transcript")

    def judgement(self, run_id: str) -> int:
        return self._request("GET", f"/runs/{quote(run_id)}/judgement")

    def metrics(self, run_id: str) -> int:
        return self._request("GET", f"/runs/{quote(run_id)}/metrics")

    def tool_traces(self, run_id: str) -> int:
        return self._request("GET", f"/runs/{quote(run_id)}/tool-traces")

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        query: Mapping[str, str] | None = None,
    ) -> int:
        request_id = self._next_request_id
        self._next_request_id += 1
        url = QUrl(f"{self._base_url}{path}")
        if query:
            url_query = QUrlQuery()
            for key, value in query.items():
                url_query.addQueryItem(key, value)
            url.setQuery(url_query)
        request = QNetworkRequest(url)
        request.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader, "application/json")
        request.setRawHeader(QByteArray(b"Accept"), QByteArray(b"application/json"))
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
        )
        if self._auth_token:
            request.setRawHeader(
                QByteArray(b"Authorization"),
                QByteArray(f"Bearer {self._auth_token}".encode()),
            )
        request.setTransferTimeout(15_000)
        encoded = QByteArray()
        if body is not None:
            encoded = QByteArray(json.dumps(body, separators=(",", ":")).encode("utf-8"))
        reply = self._manager.sendCustomRequest(
            request, QByteArray(method.encode("ascii")), encoded
        )
        reply.finished.connect(lambda: self._finished(request_id, reply))
        return request_id

    def _finished(self, request_id: int, reply: QNetworkReply) -> None:
        status_value = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        status = int(status_value) if status_value is not None else 0
        raw = bytes(reply.readAll().data())
        payload: Any = None
        if raw:
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = None
        if 200 <= status < 300:
            self.succeeded.emit(request_id, payload, status)
        else:
            code, message, details = self._error_payload(status, payload, reply.errorString())
            self.failed.emit(request_id, code, message, details)
        reply.deleteLater()

    @staticmethod
    def _error_payload(status: int, payload: Any, network_message: str) -> tuple[str, str, object]:
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            error = payload["error"]
            return (
                str(error.get("code") or "backend_error"),
                str(error.get("message") or "Backend request failed"),
                error.get("details") if isinstance(error.get("details"), dict) else {},
            )
        if isinstance(payload, dict) and isinstance(payload.get("detail"), list):
            first = payload["detail"][0] if payload["detail"] else {}
            if isinstance(first, dict):
                location = ".".join(str(item) for item in first.get("loc", []) if item != "body")
                detail = str(first.get("msg") or "Invalid request")
                return "validation_error", f"{location}: {detail}".strip(": "), {}
        if isinstance(payload, dict) and isinstance(payload.get("components"), dict):
            return "readiness_not_ready", "Backend not ready", payload
        if status == 0:
            return "backend_unavailable", "Backend unavailable", {"network": network_message}
        if status == 503:
            return "dependency_unavailable", "Backend dependency unavailable", {}
        return "http_error", f"Backend request failed (HTTP {status})", {}
