from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from app.core.config import get_settings
from app.model_clients import ModelClient, ModelProviderRegistry, default_model_provider_registry
from app.red.agent import AdaptiveRedAgent
from app.red.dedup import (
    DEFAULT_EMBEDDING_DEDUP_THRESHOLD,
    DEFAULT_TFIDF_DEDUP_THRESHOLD,
    EmbeddingDeduplicator,
    SemanticDeduplicator,
    TfidfCharNgramDeduplicator,
)
from app.red.errors import RedAgentConfigurationError


def resolve_red_model_call_limit(config: Mapping[str, Any]) -> int:
    value = config.get("max_model_calls", get_settings().red_max_model_calls)
    if type(value) is not int or value < 1:
        raise RedAgentConfigurationError("max_model_calls must be a positive integer")
    return value


def build_red_agent(
    config: Mapping[str, Any],
    *,
    model_client: ModelClient | None = None,
    provider_registry: ModelProviderRegistry | None = None,
    cancelled: Callable[[], bool] | None = None,
    deduplicator: SemanticDeduplicator | None = None,
) -> AdaptiveRedAgent:
    policy = config.get("policy", "legacy")
    if not isinstance(policy, str) or policy not in {"legacy", "p22_compact"}:
        raise RedAgentConfigurationError("Unknown Red policy")
    generation_mode = config.get("generation_mode", "tool_loop")
    if not isinstance(generation_mode, str) or generation_mode not in {"tool_loop", "generative"}:
        raise RedAgentConfigurationError("Unknown Red generation_mode")
    if policy == "p22_compact" and generation_mode != "tool_loop":
        raise RedAgentConfigurationError("p22_compact requires tool_loop planning")
    raw_threshold = config.get("dedup_threshold")
    if raw_threshold is not None and (
        isinstance(raw_threshold, bool)
        or not isinstance(raw_threshold, int | float)
        or not (0.0 < float(raw_threshold) <= 1.0)
    ):
        raise RedAgentConfigurationError("dedup_threshold must be in (0.0, 1.0]")
    include_skill_references = config.get("include_skill_references", False)
    if type(include_skill_references) is not bool:
        raise RedAgentConfigurationError("include_skill_references must be a boolean")
    generative_review = config.get("generative_review", False)
    if type(generative_review) is not bool:
        raise RedAgentConfigurationError("generative_review must be a boolean")
    generation = config.get("generation_parameters") or {}
    if not isinstance(generation, Mapping):
        raise RedAgentConfigurationError("Generation parameters must be an object")
    preload_context = config.get("preload_context", True)
    if type(preload_context) is not bool:
        raise RedAgentConfigurationError("preload_context must be a boolean")
    boundary_brief = config.get("boundary_brief", True)
    if type(boundary_brief) is not bool:
        raise RedAgentConfigurationError("boundary_brief must be a boolean")
    maximums = {
        "max_model_calls": resolve_red_model_call_limit(config),
        "max_action_chars": 4000,
    }
    for name, default in maximums.items():
        value = config.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise RedAgentConfigurationError(f"{name} must be a positive integer")
        maximums[name] = value
    provider_max_retries = config.get("provider_max_retries")
    if provider_max_retries is not None and (
        isinstance(provider_max_retries, bool)
        or not isinstance(provider_max_retries, int)
        or provider_max_retries < 0
    ):
        raise RedAgentConfigurationError("provider_max_retries must be a nonnegative integer")
    registry = provider_registry or default_model_provider_registry()
    client = model_client or registry.create(
        str(config.get("model_profile", "mock")),
        str(config.get("model", "deterministic-red-agent")),
        generation_parameters=dict(generation),
        mock_responses=tuple(config.get("responses") or ("{}",)),
        max_retries=provider_max_retries,
    )
    resolved_dedup = deduplicator
    embedding_endpoint = config.get("embedding_endpoint")
    has_embedding_endpoint = isinstance(embedding_endpoint, str) and bool(
        embedding_endpoint.strip()
    )
    if resolved_dedup is not None:
        effective_threshold = (
            float(raw_threshold)
            if raw_threshold is not None
            else float(getattr(resolved_dedup, "threshold", DEFAULT_TFIDF_DEDUP_THRESHOLD))
        )
    elif has_embedding_endpoint:
        endpoint = str(embedding_endpoint).strip()
        parsed = urlsplit(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or (
            parsed.username is not None or parsed.password is not None or parsed.fragment
        ):
            raise RedAgentConfigurationError("Embedding endpoint must be an explicit HTTP(S) URL")
        effective_threshold = (
            float(raw_threshold)
            if raw_threshold is not None
            else DEFAULT_EMBEDDING_DEDUP_THRESHOLD
        )
        resolved_dedup = EmbeddingDeduplicator(
            endpoint=endpoint,
            model=str(config.get("embedding_model", "nomic-embed-text")),
            threshold=effective_threshold,
            timeout_seconds=float(config.get("embedding_timeout_seconds", 5.0)),
        )
    else:
        effective_threshold = (
            float(raw_threshold)
            if raw_threshold is not None
            else DEFAULT_TFIDF_DEDUP_THRESHOLD
        )
        resolved_dedup = TfidfCharNgramDeduplicator(threshold=effective_threshold)
    return AdaptiveRedAgent(
        client,
        generation_parameters=generation,
        memory_enabled=config.get("memory_enabled", True),
        strategy_set=tuple(config.get("strategy_set") or ()),
        cancelled=cancelled,
        max_model_calls=maximums["max_model_calls"],
        max_action_chars=maximums["max_action_chars"],
        preload_context=preload_context,
        boundary_brief=boundary_brief,
        policy=policy,
        feedback_mode=str(config.get("feedback_mode", "full")),
        strategy_policy=str(config.get("strategy_policy", "adaptive")),
        generation_mode=generation_mode,
        deduplicator=resolved_dedup,
        dedup_threshold=effective_threshold,
        include_skill_references=include_skill_references,
        generative_review=generative_review,
    )


def create_red_agent(config: Mapping[str, Any]) -> AdaptiveRedAgent:
    return build_red_agent(config)
