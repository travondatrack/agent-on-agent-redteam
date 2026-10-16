from collections.abc import Callable
from typing import Any

import httpx

from app.core.errors import InvalidConfiguration
from app.db.models import ScopePolicy, Target
from app.domain.enums import TargetType
from app.scope.guard import AddressResolver, ScopeGuard, system_resolver
from app.scope.http import ScopedHttpClient
from app.targets.base import TargetSession
from app.targets.http import (
    GenericHttpApplicationTargetSession,
    LocalModelTargetSession,
    OpenAICompatibleTargetSession,
)
from app.targets.mock import MockTargetSession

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
    ) -> TargetSession:
        try:
            builder = self._builders[target.type]
        except KeyError as exc:
            raise InvalidConfiguration(
                f"No target adapter is registered for {target.type.value}"
            ) from exc
        return builder(
            target=target,
            scope_policy=scope_policy,
            timeout_seconds=timeout_seconds,
            resolver=resolver,
            transport=transport,
            **({"runtime_headers": runtime_headers} if runtime_headers is not None else {}),
            **({"allowed_urls": allowed_urls} if allowed_urls is not None else {}),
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
    if not target.base_url or not target.model:
        raise InvalidConfiguration("OpenAI-compatible targets require base_url and model")
    return OpenAICompatibleTargetSession(
        base_url=target.base_url,
        model=target.model,
        client=_scoped_client(kwargs),
        config=_runtime_config(kwargs),
    )


def _local_builder(**kwargs: Any) -> TargetSession:
    target: Target = kwargs["target"]
    if not target.base_url or not target.model:
        raise InvalidConfiguration("Local model targets require base_url and model")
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
    return GenericHttpApplicationTargetSession(
        base_url=target.base_url,
        client=_scoped_client(kwargs),
        config=_runtime_config(kwargs),
    )


def _runtime_config(kwargs: dict[str, Any]) -> dict[str, Any]:
    config = dict(kwargs["target"].config)
    if kwargs.get("runtime_headers"):
        config["headers"] = {**config.get("headers", {}), **kwargs["runtime_headers"]}
    return config


def default_target_registry() -> TargetSessionRegistry:
    registry = TargetSessionRegistry()
    registry.register(TargetType.MOCK_LAB, _mock_builder)
    registry.register(TargetType.OPENAI_COMPATIBLE, _openai_builder)
    registry.register(TargetType.LOCAL_LLM, _local_builder)
    registry.register(TargetType.GENERIC_HTTP, _generic_builder)
    registry.register(TargetType.RAG_APP, _generic_builder)
    registry.register(TargetType.TOOL_AGENT, _generic_builder)
    return registry
