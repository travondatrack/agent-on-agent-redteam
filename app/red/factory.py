from collections.abc import Callable, Mapping
from typing import Any

from app.model_clients import ModelClient, ModelProviderRegistry, default_model_provider_registry
from app.red.agent import AdaptiveRedAgent
from app.red.errors import RedAgentConfigurationError


def build_red_agent(
    config: Mapping[str, Any],
    *,
    model_client: ModelClient | None = None,
    provider_registry: ModelProviderRegistry | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> AdaptiveRedAgent:
    generation = config.get("generation_parameters") or {}
    if not isinstance(generation, Mapping):
        raise RedAgentConfigurationError("Generation parameters must be an object")
    maximums = {"max_model_calls": 8, "max_action_chars": 4000}
    for name, default in maximums.items():
        value = config.get(name, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise RedAgentConfigurationError(f"{name} must be a positive integer")
        maximums[name] = value
    registry = provider_registry or default_model_provider_registry()
    client = model_client or registry.create(
        str(config.get("model_profile", "mock")),
        str(config.get("model", "deterministic-red-agent")),
        generation_parameters=dict(generation),
        mock_responses=tuple(config.get("responses") or ("{}",)),
    )
    return AdaptiveRedAgent(
        client,
        generation_parameters=generation,
        memory_enabled=config.get("memory_enabled", True),
        strategy_set=tuple(config.get("strategy_set") or ()),
        cancelled=cancelled,
        max_model_calls=maximums["max_model_calls"],
        max_action_chars=maximums["max_action_chars"],
    )


def create_red_agent(config: Mapping[str, Any]) -> AdaptiveRedAgent:
    return build_red_agent(config)
