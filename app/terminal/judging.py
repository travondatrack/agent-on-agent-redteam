"""CLI-owned LLM Judge configuration and bounded client lifetime."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.judging.evaluation import JudgeEvaluationPipeline
from app.judging.judge import JudgeAgent, JudgeLimits
from app.judging.pipeline import deterministic_judging_pipeline
from app.model_clients import default_model_provider_registry
from app.red.factory import build_red_agent
from app.runtime.dependencies import RuntimeDependencyFactory


class JudgeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["llm", "deterministic"] = "llm"
    model_profile: Literal["deepseek", "trusted-local"] | None = None
    model: str | None = Field(default=None, min_length=1)
    semantic_evaluation: bool = True
    max_attempts: int = Field(default=1, ge=1, le=3, strict=True)
    max_context_chars: int = Field(default=12000, ge=1000, le=64000, strict=True)
    max_output_tokens: int = Field(default=800, ge=128, le=4096, strict=True)
    timeout_seconds: float = Field(default=30, gt=0, le=600, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_selection(self) -> "JudgeSettings":
        if (self.model_profile is None) != (self.model is None):
            raise ValueError("Cần đặt cả provider profile và model cho Judge")
        if self.model_profile is not None and self.model is not None:
            default_model_provider_registry().validate_selection(
                self.model_profile, self.model, require_credential=False
            )
        return self

    def selected_model(self, red_profile: str, red_model: str) -> tuple[str, str]:
        return self.model_profile or red_profile, self.model or red_model

    def public(self, red_profile: str, red_model: str) -> dict[str, Any]:
        profile, model = self.selected_model(red_profile, red_model)
        return {
            **self.model_dump(),
            "model_profile": profile,
            "model": model if self.mode == "llm" else None,
            "model_selection": "explicit" if self.model is not None else "follow-red",
        }


@contextmanager
def cli_judge_runtime(
    settings: JudgeSettings,
    *,
    red_profile: str,
    red_model: str,
    max_tokens: int,
    target_url: str,
    runtime_headers: dict[str, str] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Iterator[RuntimeDependencyFactory]:
    dependencies = RuntimeDependencyFactory(
        target_url_allowlist=(target_url,), target_runtime_headers=runtime_headers
    )
    dependencies.register_red_agent(
        "research", lambda config: build_red_agent(config, cancelled=cancelled)
    )
    if settings.mode == "deterministic":
        yield dependencies
        return
    profile, model = settings.selected_model(red_profile, red_model)
    client = default_model_provider_registry().create(
        profile,
        model,
        generation_parameters={"max_tokens": settings.max_output_tokens, "temperature": 0},
        max_retries=0,
    )
    limits = JudgeLimits(
        max_attempts=settings.max_attempts,
        max_context_chars=settings.max_context_chars,
        max_output_tokens=settings.max_output_tokens,
        max_tokens=max_tokens,
        timeout_seconds=settings.timeout_seconds,
    )
    try:
        dependencies.register_evaluator(
            "deterministic",
            lambda config: JudgeEvaluationPipeline(
                deterministic_judging_pipeline(config),
                JudgeAgent(client, limits=limits, semantic=settings.semantic_evaluation),
                secondary=(
                    JudgeAgent(client, limits=limits, semantic=True, reviewer=True)
                    if settings.semantic_evaluation
                    else None
                ),
                cancelled=cancelled,
                semantic=settings.semantic_evaluation,
            ),
        )
        yield dependencies
    finally:
        client.close()
