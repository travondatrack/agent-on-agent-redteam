"""Local-owned LLM Judge configuration and bounded client lifetime."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from app.judging.evaluation import JudgeEvaluationPipeline
from app.judging.judge import JudgeAgent, JudgeLimits
from app.judging.pipeline import deterministic_judging_pipeline
from app.judging.routing import RoutedEvaluationPipeline
from app.model_clients import ModelProviderRegistry, default_model_provider_registry
from app.red.factory import build_red_agent
from app.runtime.dependencies import RuntimeDependencyFactory
from app.schemas.judge_settings import JudgeSettings
from app.targets.factory import default_target_registry
from app.targets.instrumentation import TrustedConnection


@contextmanager
def local_judge_runtime(
    settings: JudgeSettings,
    *,
    red_profile: str,
    red_model: str,
    max_tokens: int,
    target_url: str,
    runtime_headers: dict[str, str] | None = None,
    cancelled: Callable[[], bool] | None = None,
    concerns: tuple[str, ...] = (),
    connection: TrustedConnection | None = None,
    browser_state_env: str | None = None,
    provider_registry: ModelProviderRegistry | None = None,
) -> Iterator[RuntimeDependencyFactory]:
    """Build bounded Red Agent, target, and Judge dependencies for a local run."""
    active_registry = provider_registry or default_model_provider_registry()
    dependencies = RuntimeDependencyFactory(
        target_url_allowlist=(target_url,),
        target_runtime_headers=runtime_headers,
        target_registry=default_target_registry(
            connection, browser_state_env=browser_state_env, cancelled=cancelled
        ),
    )
    dependencies.register_red_agent(
        "research",
        lambda config: build_red_agent(
            config, provider_registry=active_registry, cancelled=cancelled
        ),
    )
    if settings.adjudication_mode == "deterministic_only" or settings.mode == "deterministic":
        dependencies.register_evaluator(
            "deterministic",
            lambda config: RoutedEvaluationPipeline(
                lambda concern: deterministic_judging_pipeline(
                    {**config, "vulnerability_class": concern}
                ),
                concerns or (str(config.get("vulnerability_class")),),
            ),
        )
        yield dependencies
        return
    profile, model = settings.selected_model(red_profile, red_model)
    client = active_registry.create(
        profile,
        model,
        generation_parameters={
            "max_tokens": settings.max_output_tokens,
            "temperature": 0,
            **({"seed": settings.seed} if settings.seed is not None else {}),
        },
        max_retries=0,
    )
    limits = JudgeLimits(
        max_attempts=settings.max_attempts,
        max_context_chars=settings.max_context_chars,
        max_output_tokens=settings.max_output_tokens,
        max_tokens=max_tokens,
        timeout_seconds=settings.timeout_seconds,
    )
    use_semantic = settings.semantic_evaluation or settings.adjudication_mode == "llm_only"
    try:
        def _build_hybrid(config: Mapping[str, Any]) -> RoutedEvaluationPipeline:
            return RoutedEvaluationPipeline(
                lambda concern: JudgeEvaluationPipeline(
                    deterministic_judging_pipeline({**config, "vulnerability_class": concern}),
                    JudgeAgent(client, limits=limits, semantic=use_semantic),
                    secondary=(
                        JudgeAgent(client, limits=limits, semantic=True, reviewer=True)
                        if use_semantic
                        else None
                    ),
                    cancelled=cancelled,
                    semantic=use_semantic,
                    skip_deterministic=(settings.adjudication_mode == "llm_only"),
                ),
                concerns or (str(config.get("vulnerability_class")),),
            )

        # Register under both the effective provider/llm keys and legacy "deterministic"
        # so new runs persist accurate provider metadata while historical runs still replay.
        for provider_key in dict.fromkeys(("deterministic", "llm", profile)):
            dependencies.register_evaluator(provider_key, _build_hybrid)
        yield dependencies
    finally:
        client.close()
