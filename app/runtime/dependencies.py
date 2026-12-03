from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from app.core.errors import InvalidConfiguration
from app.db.models import Campaign
from app.judging.configuration import validate_fixture_evaluator_target
from app.judging.factory import judge_factory
from app.judging.judge import JudgeLimits
from app.judging.pipeline import deterministic_judging_pipeline
from app.model_clients import default_model_provider_registry
from app.observations import ObservationProjector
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
    observation_projector: ObservationProjector | None = None


class RuntimeDependencyFactory:
    def __init__(
        self,
        *,
        target_registry: TargetSessionRegistry | None = None,
        target_url_allowlist: tuple[str, ...] | None = None,
        target_runtime_headers: dict[str, str] | None = None,
        observation_projector: ObservationProjector | None = None,
    ) -> None:
        self.target_registry = target_registry or default_target_registry()
        self.target_url_allowlist = target_url_allowlist
        self.target_runtime_headers = target_runtime_headers
        # Trusted startup code only, never a manifest-provided import path.
        self.observation_projector = observation_projector

        self.red_agent_factories: dict[str, RedAgentFactory] = {
            "mock": deterministic_red_agent,
            "research": create_red_agent,
        }

        self.evaluator_factories: dict[str, EvaluatorFactory] = {
            "deterministic": deterministic_judging_pipeline,
            "llm": self._build_llm_evaluator,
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
        inference = campaign.target.config.get("inference_policy")
        if (
            isinstance(inference, dict) and "spending_authorized" in inference
            and inference["spending_authorized"] is not True
        ):
            raise InvalidConfiguration("Online execution requires explicit spending authorization")

        red_profile = campaign.red_agent_profile
        judge_profile = campaign.judge_profile
        validate_fixture_evaluator_target(judge_profile, campaign.target.type)

        red_provider = str(red_profile.get("provider", "mock"))
        judge_provider = str(judge_profile.get("provider", "mock"))
        if (red_provider == "research" and campaign.experiment_metadata.get("experiment")
            and "policy" not in self._profile_config(red_profile)):
            raise InvalidConfiguration(
                "RED_POLICY_UNRECORDED: historical trials cannot resume under an inferred policy"
            )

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
        if binding := (campaign.experiment_metadata or {}).get("experiment"):
            target_options["execution_binding"] = binding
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

        red_config = dict(self._red_profile_config(red_profile))
        provider_max_retries = (campaign.experiment_metadata or {}).get(
            "provider_max_retries"
        )
        if provider_max_retries is not None:
            snapshot = (campaign.experiment_metadata or {}).get(
                "experiment_snapshot"
            ) or {}
            trials = snapshot.get("trials") or []
            if not trials:
                raise InvalidConfiguration(
                    "Scoped Red retry policy requires an effective execution snapshot"
                )
            for trial in trials:
                route = (trial.get("effective") or {}).get("red_route") or {}
                if route.get("max_retries") != provider_max_retries:
                    raise InvalidConfiguration(
                        "Effective Red route retry policy differs from the scoped "
                        "execution configuration"
                    )
            red_config["provider_max_retries"] = provider_max_retries
        eval_config = dict(self._profile_config(judge_profile))
        if judge_provider == "llm":
            if "model" not in eval_config and judge_profile.get("model"):
                eval_config["model"] = judge_profile.get("model")
            if "model_profile" not in eval_config and red_profile.get("model_profile"):
                eval_config["model_profile"] = red_profile.get("model_profile")
        return ExecutionDependencies(
            red_agent=red_factory(red_config),
            target_session=target_session,
            evaluator=evaluator_factory(eval_config),
            observation_projector=self.observation_projector,
        )

    @staticmethod
    def _build_llm_evaluator(config: Mapping[str, Any]) -> EvaluationPipelineProtocol:
        profile = config.get("model_profile")
        model = config.get("model")
        if not isinstance(profile, str) or not isinstance(model, str) or profile == "mock":
            return deterministic_judging_pipeline(config)
        try:
            registry = default_model_provider_registry()
            registry.validate_selection(profile, model, require_credential=True)
            client_factory = lambda: registry.create(  # noqa: E731
                profile,
                model,
                generation_parameters={"max_tokens": 800, "temperature": 0},
                max_retries=0,
            )
            return judge_factory(client_factory, limits=JudgeLimits())(config)
        except InvalidConfiguration:
            return deterministic_judging_pipeline(config)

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
