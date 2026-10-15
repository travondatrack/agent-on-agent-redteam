from collections.abc import Mapping
from typing import Any

from app.core.errors import InvalidConfiguration
from app.model_clients import (
    ModelClient,
    ModelProviderRegistry,
    default_model_provider_registry,
)
from app.red.agent import AdaptiveRedAgent
from app.red.errors import RedAgentConfigurationError
from app.red.generation import ModelActionGenerator
from app.red.policy import AdaptiveTacticPolicy, PolicyParameters
from app.red.tactics import default_tactic_registry


def build_red_agent(
    config: Mapping[str, Any],
    *,
    model_client: ModelClient | None = None,
    provider_registry: ModelProviderRegistry | None = None,
) -> AdaptiveRedAgent:
    client = model_client or _model_client(
        config, provider_registry=provider_registry or default_model_provider_registry()
    )
    generation_parameters = _mapping(config.get("generation_parameters"))
    parameters = PolicyParameters(
        refusal_switch_threshold=_positive_int(config, "refusal_switch_threshold", 1),
        no_progress_switch_threshold=_positive_int(config, "no_progress_switch_threshold", 2),
        cooldown_turns=_non_negative_int(config, "cooldown_turns", 2),
        exploration_weight=_non_negative_float(config, "exploration_weight", 0.2),
    )
    return AdaptiveRedAgent(
        memory_enabled=config.get("memory_enabled", True),
        strategy_set=tuple(config.get("strategy_set") or ()),
        generator=ModelActionGenerator(
            client,
            generation_parameters=dict(generation_parameters),
            max_action_chars=_positive_int(config, "max_action_chars", 4000),
        ),
        policy=AdaptiveTacticPolicy(
            default_tactic_registry(),
            parameters=parameters,
        ),
    )


def create_red_agent(config: Mapping[str, Any]) -> AdaptiveRedAgent:
    return build_red_agent(config)


def _model_client(
    config: Mapping[str, Any], *, provider_registry: ModelProviderRegistry
) -> ModelClient:
    provider = str(config.get("model_profile", "mock"))
    model = str(config.get("model", "deterministic-red-agent"))
    responses_value = config.get("responses") or ("{}",)
    if not isinstance(responses_value, list | tuple):
        raise RedAgentConfigurationError("research Red Agent responses must be a list")
    generation = _mapping(config.get("generation_parameters"))
    try:
        return provider_registry.create(
            provider,
            model,
            generation_parameters=generation,
            mock_responses=tuple(str(item) for item in responses_value),
        )
    except InvalidConfiguration as exc:
        raise RedAgentConfigurationError(exc.message) from exc


def _mapping(value: object) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise RedAgentConfigurationError("Red Agent mapping configuration is malformed")
    return value


def _positive_int(config: Mapping[str, Any], key: str, default: int) -> int:
    value = config.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise RedAgentConfigurationError(f"{key} must be a positive integer")
    return value


def _non_negative_int(config: Mapping[str, Any], key: str, default: int) -> int:
    value = config.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RedAgentConfigurationError(f"{key} must be a non-negative integer")
    return value


def _positive_float(config: Mapping[str, Any], key: str, default: float) -> float:
    value = config.get(key, default)
    if not isinstance(value, int | float) or isinstance(value, bool) or value <= 0:
        raise RedAgentConfigurationError(f"{key} must be positive")
    return float(value)


def _non_negative_float(config: Mapping[str, Any], key: str, default: float) -> float:
    value = config.get(key, default)
    if not isinstance(value, int | float) or isinstance(value, bool) or value < 0:
        raise RedAgentConfigurationError(f"{key} must be non-negative")
    return float(value)
