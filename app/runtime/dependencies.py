from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from app.core.errors import InvalidConfiguration
from app.db.models import Campaign
from app.judging.configuration import validate_fixture_evaluator_target
from app.judging.pipeline import deterministic_judging_pipeline
from app.red.factory import create_red_agent
from app.runtime.builtins import deterministic_evaluator, deterministic_red_agent
from app.runtime.protocols import EvaluationPipelineProtocol, RedAgentProtocol
from app.targets import TargetSession, TargetSessionRegistry, default_target_registry

RedAgentFactory = Callable[[Mapping[str, Any]], RedAgentProtocol]
EvaluatorFactory = Callable[[Mapping[str, Any]], EvaluationPipelineProtocol]


@dataclass(slots=True)
class ExecutionDependencies:
    red_agent: RedAgentProtocol
    target_session: TargetSession
    evaluator: EvaluationPipelineProtocol


class RuntimeDependencyFactory:
    def __init__(
        self,
        *,
        target_registry: TargetSessionRegistry | None = None,
        target_url_allowlist: tuple[str, ...] | None = None,
        target_runtime_headers: dict[str, str] | None = None,
    ) -> None:
        self.target_registry = target_registry or default_target_registry()
        self.target_url_allowlist = target_url_allowlist
        self.target_runtime_headers = target_runtime_headers

        self.red_agent_factories: dict[str, RedAgentFactory] = {
            "mock": deterministic_red_agent,
            "research": create_red_agent,
        }

        self.evaluator_factories: dict[str, EvaluatorFactory] = {
            "deterministic": deterministic_judging_pipeline,
            "mock": deterministic_evaluator,
        }

    def register_red_agent(self, provider: str, factory: RedAgentFactory) -> None:
        self.red_agent_factories[provider] = factory

    def register_evaluator(self, provider: str, factory: EvaluatorFactory) -> None:
        self.evaluator_factories[provider] = factory

    def create(
        self,
        campaign: Campaign,
        *,
        target_request_timeout_seconds: float,
    ) -> ExecutionDependencies:
        if not campaign.target.is_enabled:
            raise InvalidConfiguration("Campaign target is disabled")

        red_profile = campaign.red_agent_profile
        judge_profile = campaign.judge_profile
        validate_fixture_evaluator_target(judge_profile, campaign.target.type)

        red_provider = str(red_profile.get("provider", "mock"))
        judge_provider = str(judge_profile.get("provider", "mock"))

        try:
            red_factory = self.red_agent_factories[red_provider]
        except KeyError as exc:
            raise InvalidConfiguration(
                f"No Red Agent factory is registered for provider {red_provider!r}"
            ) from exc

        try:
            evaluator_factory = self.evaluator_factories[judge_provider]
        except KeyError as exc:
            raise InvalidConfiguration(
                f"No evaluation factory is registered for provider {judge_provider!r}"
            ) from exc

        target_options: dict[str, Any] = {}
        if self.target_url_allowlist is not None:
            target_options["allowed_urls"] = self.target_url_allowlist
        if self.target_runtime_headers is not None:
            target_options["runtime_headers"] = self.target_runtime_headers
        target_session = self.target_registry.create(
            campaign.target,
            campaign.scope_policy,
            timeout_seconds=target_request_timeout_seconds,
            **target_options,
        )

        return ExecutionDependencies(
            red_agent=red_factory(self._red_profile_config(red_profile)),
            target_session=target_session,
            evaluator=evaluator_factory(self._profile_config(judge_profile)),
        )

    @staticmethod
    def _profile_config(profile: Mapping[str, Any]) -> Mapping[str, Any]:
        value = profile.get("config") or {}
        if not isinstance(value, Mapping):
            raise InvalidConfiguration("Runtime profile config must be an object")
        return value

    @staticmethod
    def _red_profile_config(profile: Mapping[str, Any]) -> Mapping[str, Any]:
        config = dict(RuntimeDependencyFactory._profile_config(profile))
        config.update(
            {
                "model_profile": profile.get("model_profile", "mock"),
                "model": profile.get("model", "deterministic-red-agent"),
                "generation_parameters": profile.get("generation_parameters") or {},
                "memory_enabled": profile.get("memory_enabled", True),
                "strategy_set": profile.get("strategy_set") or [],
            }
        )
        return config
