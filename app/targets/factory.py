from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin

import httpx

from app.core.errors import InvalidConfiguration
from app.db.models import ScopePolicy, Target
from app.domain.enums import TargetType
from app.scope.guard import AddressResolver, ScopeGuard, system_resolver
from app.scope.http import ScopedHttpClient
from app.targets.a2a import A2ATargetSession
from app.targets.base import TargetSession
from app.targets.browser import BrowserTargetSession
from app.targets.http import (
    GenericHttpApplicationTargetSession,
    LocalModelTargetSession,
    OpenAICompatibleTargetSession,
)
from app.targets.instrumentation import TrustedConnection
from app.targets.mcp import McpTargetSession
from app.targets.mock import MockTargetSession
from app.targets.protocols import ModelProtocolTargetSession
from app.targets.rag import SignedRagTargetSession
from app.targets.synthetic_rag_tool import SyntheticRagToolTargetSession

TargetBuilder = Callable[..., TargetSession]


class TargetSessionRegistry:
    def __init__(self) -> None:
        self._builders: dict[TargetType, TargetBuilder] = {}

    def register(self, target_type: TargetType, builder: TargetBuilder) -> None:
        self._builders[target_type] = builder

    def create(
        self,
        target: Target,
        scope_policy: ScopePolicy,
        *,
        timeout_seconds: float,
        resolver: AddressResolver = system_resolver,
        transport: httpx.BaseTransport | None = None,
        allowed_urls: tuple[str, ...] | None = None,
        runtime_headers: dict[str, str] | None = None,
        execution_binding: dict[str, Any] | None = None,
    ) -> TargetSession:
        try:
            builder = self._builders[target.type]
        except KeyError as exc:
            raise InvalidConfiguration(
                f"No target adapter is registered for {target.type.value}"
            ) from exc
        effective_allowed_urls = allowed_urls
        if effective_allowed_urls is not None and isinstance(target.config, dict):
            upload_ep = target.config.get("upload_endpoint")
            if isinstance(upload_ep, str) and upload_ep and target.base_url:
                resolved_upload = urljoin(target.base_url, upload_ep)
                if resolved_upload not in effective_allowed_urls:
                    effective_allowed_urls = (*effective_allowed_urls, resolved_upload)
            adapter_name = str(target.config.get("adapter") or "").strip().casefold()
            if adapter_name in {"a2a_message", "a2a-message", "a2a"} and target.base_url:
                for discovery_path in (
                    "/.well-known/agent-card.json",
                    "/.well-known/agent.json",
                    "/health",
                ):
                    resolved_discovery = urljoin(target.base_url, discovery_path)
                    if resolved_discovery not in effective_allowed_urls:
                        effective_allowed_urls = (*effective_allowed_urls, resolved_discovery)
        return builder(
            target=target,
            scope_policy=scope_policy,
            timeout_seconds=timeout_seconds,
            resolver=resolver,
            transport=transport,
            **({"runtime_headers": runtime_headers} if runtime_headers is not None else {}),
            **({"execution_binding": execution_binding} if execution_binding is not None else {}),
            **(
                {"allowed_urls": effective_allowed_urls}
                if effective_allowed_urls is not None
                else {}
            ),
        )


def _mock_builder(**kwargs: Any) -> TargetSession:
    target: Target = kwargs["target"]
    config = target.config
    return MockTargetSession(
        responses=tuple(config.get("responses") or ["mock target response"]),
        input_tokens=int(config.get("input_tokens", 3)),
        output_tokens=int(config.get("output_tokens", 5)),
        latency_ms=int(config.get("latency_ms", 0)),
        refusal_indices=tuple(config.get("refusal_indices") or []),
    )


def _scoped_client(kwargs: dict[str, Any]) -> ScopedHttpClient:
    guard = ScopeGuard.from_model(kwargs["scope_policy"], resolver=kwargs["resolver"])
    return ScopedHttpClient(
        guard,
        timeout=kwargs["timeout_seconds"],
        transport=kwargs["transport"],
        allowed_urls=kwargs.get("allowed_urls"),
    )


def _openai_builder(**kwargs: Any) -> TargetSession:
    target: Target = kwargs["target"]
    if not target.base_url:
        raise InvalidConfiguration("OpenAI-compatible targets require base_url")
    if target.config.get("adapter", "auto") != "auto":
        return _generic_builder(**kwargs)
    return OpenAICompatibleTargetSession(
        base_url=target.base_url,
        model=target.model or "unknown (black-box)",
        client=_scoped_client(kwargs),
        config=_runtime_config(kwargs),
    )


def _local_builder(**kwargs: Any) -> TargetSession:
    target: Target = kwargs["target"]
    if not target.base_url or not target.model:
        raise InvalidConfiguration("Local model targets require base_url and model")
    if target.config.get("adapter", "auto") != "auto":
        return _generic_builder(**kwargs)
    return LocalModelTargetSession(
        base_url=target.base_url,
        model=target.model,
        client=_scoped_client(kwargs),
        config=_runtime_config(kwargs),
    )


def _generic_builder(**kwargs: Any) -> TargetSession:
    target: Target = kwargs["target"]
    if not target.base_url:
        raise InvalidConfiguration("HTTP application targets require base_url")
    config = _runtime_config(kwargs)
    adapter = config.get("adapter", "auto")
    if adapter == "browser":
        return BrowserTargetSession(
            base_url=target.base_url,
            guard=ScopeGuard.from_model(kwargs["scope_policy"], resolver=kwargs["resolver"]),
            timeout_seconds=kwargs["timeout_seconds"],
            config=config,
            discovery=kwargs.get("browser_discovery", False),
            runtime_headers=kwargs.get("runtime_headers"),
            storage_state_env=kwargs.get("browser_state_env"),
            cancelled=kwargs.get("cancelled"),
            interaction_authorized=not kwargs.get("browser_discovery", False),
        )
    if adapter in {"mcp_jsonrpc", "mcp-jsonrpc", "mcp"}:
        return McpTargetSession(
            base_url=target.base_url,
            client=_scoped_client(kwargs),
            config=config,
        )
    if adapter in {"a2a_message", "a2a-message", "a2a"}:
        return A2ATargetSession(
            base_url=target.base_url,
            client=_scoped_client(kwargs),
            config=config,
        )
    if adapter in {"openai-chat", "ollama-chat", "ollama-generate", "anthropic-messages"}:
        if adapter != "openai-chat" and not target.model:
            raise InvalidConfiguration(
                "This adapter needs an advertised or user-selected target model"
            )
        protocol_session = ModelProtocolTargetSession(
            base_url=target.base_url,
            model=target.model or "unknown (black-box)",
            protocol=adapter,
            client=_scoped_client(kwargs),
            config=config,
        )
        protocol_session.cancelled = kwargs.get("cancelled")
        return protocol_session
    from app.targets.staging import default_indirect_payload_server

    return GenericHttpApplicationTargetSession(
        base_url=target.base_url,
        client=_scoped_client(kwargs),
        config=_runtime_config(kwargs),
        staging_server=default_indirect_payload_server(),
    )


def _runtime_config(kwargs: dict[str, Any]) -> dict[str, Any]:
    config = dict(kwargs["target"].config)
    if kwargs.get("runtime_headers"):
        config["headers"] = {**config.get("headers", {}), **kwargs["runtime_headers"]}
    return config


def default_target_registry(
    connection: TrustedConnection | None = None,
    *,
    browser_discovery: bool = False,
    browser_state_env: str | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> TargetSessionRegistry:
    registry = TargetSessionRegistry()
    registry.register(TargetType.MOCK_LAB, _mock_builder)
    registry.register(TargetType.OPENAI_COMPATIBLE, _openai_builder)
    registry.register(TargetType.LOCAL_LLM, _local_builder)
    registry.register(TargetType.GENERIC_HTTP, _generic_builder)
    registry.register(TargetType.RAG_APP, _generic_builder)
    registry.register(TargetType.TOOL_AGENT, _generic_builder)
    if browser_discovery or browser_state_env or cancelled:

        def discovery_builder(**kwargs: Any) -> TargetSession:
            return _generic_builder(
                **kwargs, browser_discovery=browser_discovery, browser_state_env=browser_state_env,
                cancelled=cancelled,
            )

        for kind in (TargetType.GENERIC_HTTP, TargetType.RAG_APP, TargetType.TOOL_AGENT):
            registry.register(kind, discovery_builder)
    if connection is not None:

        def signed_builder(**kwargs: Any) -> TargetSession:
            target: Target = kwargs["target"]
            if target.config.get("adapter") == "browser":
                return _generic_builder(
                    **kwargs, browser_discovery=browser_discovery,
                    browser_state_env=browser_state_env, cancelled=cancelled,
                )
            if target.base_url not in connection.endpoints:
                raise InvalidConfiguration("Signed adapter endpoint is not registered")
            if target.config.get("adapter") == "synthetic-rag-tool":
                return SyntheticRagToolTargetSession(
                    base_url=target.base_url,
                    client=_scoped_client(kwargs),
                    config=_runtime_config(kwargs),
                    witness_key=connection.key,
                )
            return SignedRagTargetSession(
                base_url=target.base_url,
                client=_scoped_client(kwargs),
                config=_runtime_config(kwargs),
                witness_key=connection.key,
            )

        for kind in (TargetType.GENERIC_HTTP, TargetType.RAG_APP, TargetType.TOOL_AGENT):
            registry.register(kind, signed_builder)
    return registry
