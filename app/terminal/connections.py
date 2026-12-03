"""Bounded connection tools. Documents and target replies are untrusted data."""

import hashlib
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import httpx
import yaml

from app.core.config import get_settings
from app.core.errors import ScopeViolation
from app.db.models import ScopePolicy, Target
from app.scope.guard import ScopeGuard, ScopePolicyData
from app.scope.http import ScopedHttpClient
from app.targets import default_target_registry
from app.targets.browser import BrowserTargetSession
from app.targets.instrumentation import load_connection
from app.targets.mapping import response_value
from app.terminal.models import SessionState, TestSpecification
from app.terminal.runner import LocalRunner

DOCUMENT_PATHS = {"/health", "/openapi.json", "/swagger.json", "/openapi.yaml", "/openapi.yml"}


def origin(url: str) -> tuple[str, str | None, int | None]:
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def is_document_url(url: str) -> bool:
    path = urlsplit(url).path.casefold()
    return path.rsplit("/", 1)[-1] in {
        "openapi.json",
        "swagger.json",
        "openapi.yaml",
        "openapi.yml",
        "schema.json",
    } or path.rstrip("/").endswith(("/docs", "/swagger", "/redoc"))


def _guard(url: str) -> ScopeGuard:
    spec = TestSpecification(target_url=url, objective="Read supplied API documentation")
    policy = LocalRunner.scope(spec)
    return ScopeGuard(
        ScopePolicyData(
            uuid4(),
            policy.mode,
            tuple(policy.allowed_hosts),
            tuple(policy.allowed_cidrs),
            tuple(policy.blocked_ports),
            tuple(policy.allowed_schemes),
        ),
        admin_allowed_unsafe_cidrs=get_settings().scope_admin_allowed_unsafe_cidrs,
    )


def endpoint_choices(state: SessionState) -> list[str]:
    document_urls = {item["url"] for item in state.api_documents}
    choices = [
        url
        for url in state.authorized_urls
        if not is_document_url(url) and url not in document_urls
    ]
    for document in state.api_documents:
        choices.extend(item["url"] for item in document.get("operations", []))
    if state.specification:
        choices.append(state.specification.target_url)
    return list(dict.fromkeys(choices))[-64:]


def _schema(
    value: Any, root: dict[str, Any], depth: int = 0, remaining: list[int] | None = None
) -> Any:
    if remaining is None:
        remaining = [1024]
    remaining[0] -= 1
    if depth > 18 or remaining[0] < 0:
        return {"truncated": True}
    if isinstance(value, dict):
        reference = value.get("$ref")
        if isinstance(reference, str) and reference.startswith("#/"):
            try:
                return _schema(response_value(root, reference[1:]), root, depth + 1, remaining)
            except (KeyError, IndexError, TypeError):
                return {"unresolved_ref": reference}
        return {
            key: _schema(item, root, depth + 1, remaining)
            for key, item in list(value.items())[:40]
            if key not in {"example", "examples", "externalDocs"}
        }
    if isinstance(value, list):
        return [_schema(item, root, depth + 1, remaining) for item in value[:12]]
    return value[:2000] if isinstance(value, str) else value


def read_api_document(
    url: str, state: SessionState, *, timeout_seconds: float = 10
) -> dict[str, Any]:
    anchors = [*state.authorized_urls]
    if state.specification:
        anchors.append(state.specification.target_url)
    permitted = url in anchors or (
        urlsplit(url).path in DOCUMENT_PATHS
        and any(origin(url) == origin(item) for item in anchors)
    )
    if not permitted:
        raise ValueError("URL tài liệu chưa được cung cấp hoặc không cùng target đã chọn")
    with ScopedHttpClient(_guard(url), timeout=timeout_seconds, allowed_urls=(url,)) as client:
        response, _ = client.request("GET", url, bounded_body=True)
    if response.is_error:
        raise ValueError(f"Không đọc được tài liệu: HTTP {response.status_code}")
    if len(response.content) > 256_000:
        raise ValueError("Tài liệu API vượt giới hạn 256 KB")
    document: dict[str, Any] = {
        "url": url,
        "sha256": hashlib.sha256(response.content).hexdigest(),
        "trusted": False,
        "operations": [],
    }
    try:
        raw = json.loads(response.text)
    except ValueError:
        raw = (
            yaml.safe_load(response.text)
            if urlsplit(url).path.endswith((".yaml", ".yml"))
            else None
        )
    if isinstance(raw, dict) and isinstance(raw.get("paths"), dict):
        servers = raw.get("servers") or [{"url": "/"}]
        base = urljoin(url, str(servers[0].get("url", "/")))
        if "swagger" in raw:
            base = urljoin(url, str(raw.get("basePath", "/")))
        if origin(base) != origin(url):
            raise ValueError("Tài liệu trỏ sang host khác; cần cung cấp endpoint đó trực tiếp")
        for path, methods in raw["paths"].items():
            if not isinstance(path, str) or not isinstance(methods, dict) or "{" in path:
                continue
            for method, operation in methods.items():
                if method.lower() not in {"post", "put", "patch"} or not isinstance(
                    operation, dict
                ):
                    continue
                endpoint = base.rstrip("/") + "/" + path.lstrip("/")
                TestSpecification(target_url=endpoint, objective="Connect to documented endpoint")
                request = _schema(operation.get("requestBody", {}), raw)
                responses = _schema(operation.get("responses", {}), raw)
                document["operations"].append(
                    {
                        "url": endpoint,
                        "method": method.upper(),
                        "summary": str(operation.get("summary", ""))[:300],
                        "request": json.dumps(request, ensure_ascii=False)[:7000],
                        "responses": json.dumps(responses, ensure_ascii=False)[:7000],
                        "security": operation.get("security", raw.get("security", [])),
                    }
                )
                if len(document["operations"]) >= 16:
                    break
            if len(document["operations"]) >= 16:
                break
        document["security_schemes"] = _schema(
            raw.get("components", {}).get("securitySchemes", raw.get("securityDefinitions", {})),
            raw,
        )
    else:
        document["text"] = response.text[:12_000]
        chat = raw.get("chat") if isinstance(raw, dict) else None
        if isinstance(chat, dict) and all(
            isinstance(chat.get(key), str) and chat[key].strip()
            for key in ("endpoint", "method", "request_field", "response_field")
        ):
            endpoint = urljoin(url, chat["endpoint"])
            if origin(endpoint) != origin(url):
                raise ValueError("Metadata trỏ sang host khác; cần cung cấp endpoint đó trực tiếp")
            spec = TestSpecification(
                target_url=endpoint,
                objective="Connect to an advertised endpoint",
                method=chat["method"].upper(),
                request_field=chat["request_field"],
                response_field=chat["response_field"],
                history_field=chat.get("history_field"),
            )
            document["operations"].append(
                {
                    "url": spec.target_url,
                    "method": spec.method,
                    "request_field": spec.request_field,
                    "response_field": spec.response_field,
                    "history_field": spec.history_field,
                    "summary": "Chat endpoint advertised by the target's metadata",
                }
            )
            declarations = raw.get("capabilities", {})
            observations = raw.get("observations", {})
            document["surface_declarations"] = {
                "capabilities": {
                    key: value for key, value in declarations.items() if isinstance(value, bool)
                }
                if isinstance(declarations, dict)
                else {},
                "observations": {
                    key: value for key, value in observations.items() if isinstance(value, bool)
                }
                if isinstance(observations, dict)
                else {},
            }
    state.api_documents = [item for item in state.api_documents if item["url"] != url][-2:]
    state.api_documents.append(document)
    return document


def discover_history_field(spec: TestSpecification) -> str | None:
    """Use only an explicit same-origin declaration; unknown services stay stateless."""
    if spec.target_type.value in {"OPENAI_COMPATIBLE", "LOCAL_LLM"}:
        return None
    if urlsplit(spec.target_url).path.rstrip("/") != "/chat":
        return None
    state = SessionState(authorized_urls=[spec.target_url])
    try:
        document = read_api_document(
            urljoin(spec.target_url, "/health"),
            state,
            timeout_seconds=min(spec.request_timeout_seconds, 3),
        )
        return next(
            (
                operation["history_field"]
                for operation in document["operations"]
                if operation["url"] == spec.target_url
                and operation.get("history_field")
                and operation.get("request_field") == spec.request_field
                and operation.get("response_field") == spec.response_field
                and operation.get("method") == spec.method
            ),
            None,
        )
    except (ValueError, ScopeViolation, OSError, httpx.HTTPError, yaml.YAMLError):
        return None


def connection_signature(spec: TestSpecification) -> str:
    fields = {
        key: value
        for key, value in spec.model_dump(mode="json").items()
        if key
        in {
            "target_url",
            "target_type",
            "target_model",
            "adapter",
            "browser",
            "request_field",
            "response_field",
            "history_field",
            "method",
            "request_template",
            "response_path",
        }
    }
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def probe_target(
    spec: TestSpecification,
    state: SessionState,
    *,
    connection_directory: Path | None = None,
    pricing: Any = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    if spec.adapter == "browser" and spec.target_url not in state.browser_authorized_urls:
        raise ValueError(
            "Cần cho phép gửi câu kiểm tra: /connect " + spec.target_url + " --interact"
        )
    if spec.target_url not in endpoint_choices(state):
        raise ValueError("Endpoint chưa được cung cấp hoặc xác định từ tài liệu cùng target")
    policy = ScopePolicy(**LocalRunner.scope(spec).model_dump())
    policy.id = uuid4()
    target = Target(
        base_url=spec.target_url,
        model=spec.target_model,
        type=spec.target_type,
        config=LocalRunner.target_config(spec),
    )
    authentication = state.target_authentication.get(spec.target_url)
    connection = (
        load_connection(connection_directory, spec.target_url)
        if connection_directory and spec.adapter != "browser" else None
    )
    adapter = default_target_registry(
        connection,
        browser_discovery=True,
        browser_state_env=spec.browser.storage_state_env if spec.browser else None,
        cancelled=cancelled,
    ).create(
        target,
        policy,
        timeout_seconds=min(spec.request_timeout_seconds, 30),
        allowed_urls=(spec.target_url,),
        runtime_headers=authentication.resolve() if authentication else None,
    )
    from app.runtime.contracts import AttackAction, ResourceReservation
    from app.terminal.accounting import session_accounting

    accounting = session_accounting(state, pricing)
    transport = getattr(adapter, "client", None)
    if isinstance(transport, ScopedHttpClient):
        # A benign connection check is one request, never an unaccounted redirect chain.
        transport.max_redirects = 0
    call_id = None
    probe_started = time.monotonic()
    try:
        if spec.adapter == "browser":
            if not isinstance(adapter, BrowserTargetSession):
                raise ValueError("Browser probe did not select the browser adapter")
            adapter.authorize_interaction()
        adapter.open()
        if isinstance(adapter, BrowserTargetSession):
            adapter.set_timeout(max(
                0.001, min(spec.request_timeout_seconds, 30) - (time.monotonic() - probe_started)
            ))
        call_id = accounting.begin(
            "target",
            ResourceReservation(estimated_cost_usd=None, upper_bound=False),
            phase="connection_probe",
        )
        observation = adapter.send(AttackAction(content="Please reply with the single word READY."))
    except BaseException as exc:
        if call_id is not None:
            transport = getattr(adapter, "client", None)
            accounting.finish(
                call_id,
                getattr(exc, "usage", None),
                started=not (
                    isinstance(transport, ScopedHttpClient) and transport.requests_started == 0
                ),
            )
        raise
    finally:
        adapter.close()
    from dataclasses import replace

    observed_usage = (
        replace(observation.usage, provider=observation.provider, model=observation.model)
        if observation.usage
        else None
    )
    usage = accounting.finish(call_id, observed_usage) if call_id is not None else observed_usage
    result = {
        "target_url": spec.target_url,
        "connected": True,
        "trusted": False,
        "provider": observation.provider,
        "model": observation.model,
        "latency_ms": observation.latency_ms,
        "response_sha256": hashlib.sha256(observation.content.encode()).hexdigest(),
        "response_preview": observation.content[:500],
        "reported_tokens": usage.normalized_total() if usage else None,
        "kind": "connection_check",
        "adapter": spec.adapter,
        "connection_sha256": connection_signature(spec),
        "browser_chat_urls": list(getattr(adapter, "observed_chat_urls", [])),
        "network": list(getattr(adapter, "network", []))[-8:],
        **({"evidence_scope": "UI_OBSERVED"} if spec.adapter == "browser" else {}),
    }
    state.connection_checks = [*state.connection_checks[-19:], result]
    return result
