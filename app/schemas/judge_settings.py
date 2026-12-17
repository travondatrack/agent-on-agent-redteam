"""Serializable preferences for semantic Judge selection and limits."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.model_clients import default_model_provider_registry
from app.runtime.contracts import AdjudicationMode


class JudgeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["llm", "deterministic"] = "llm"
    adjudication_mode: AdjudicationMode = "hybrid"
    model_profile: Literal["deepseek", "openai", "trusted-local", "ollama"] | None = None
    model: str | None = Field(default=None, min_length=1)
    semantic_evaluation: bool = True
    seed: int | None = Field(default=None, strict=True)
    max_attempts: int = Field(default=2, ge=1, le=3, strict=True)
    max_context_chars: int = Field(default=12000, ge=1000, le=64000, strict=True)
    max_output_tokens: int = Field(default=800, ge=128, le=4096, strict=True)
    timeout_seconds: float = Field(default=30, gt=0, le=600, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_selection(self) -> "JudgeSettings":
        if self.adjudication_mode == "deterministic_only" and "mode" not in self.model_fields_set:
            self.mode = "deterministic"
        elif self.mode == "deterministic" and "adjudication_mode" not in self.model_fields_set:
            self.adjudication_mode = "deterministic_only"
        elif self.adjudication_mode == "llm_only":
            self.mode = "llm"
        if (self.model_profile is None) != (self.model is None):
            raise ValueError("Cần đặt cả provider profile và model cho Judge")
        if (
            self.model_profile is not None
            and self.model is not None
            and self.model_profile != "ollama"
        ):
            default_model_provider_registry().validate_selection(
                self.model_profile, self.model, require_credential=False
            )
        return self

    def selected_model(self, red_profile: str, red_model: str) -> tuple[str, str]:
        return self.model_profile or red_profile, self.model or red_model

    def public(self, red_profile: str, red_model: str) -> dict[str, Any]:
        profile, model = self.selected_model(red_profile, red_model)
        uses_llm = self.adjudication_mode != "deterministic_only" and self.mode == "llm"
        return {
            **self.model_dump(),
            "model_profile": profile,
            "model": model if uses_llm else None,
            "model_selection": "explicit" if self.model is not None else "follow-red",
        }
