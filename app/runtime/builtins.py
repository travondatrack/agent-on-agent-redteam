from collections.abc import Mapping, Sequence
from typing import Any

from app.domain.enums import JudgementStatus
from app.runtime.contracts import (
    AttackAction,
    AttackContext,
    EvaluationResult,
    ResourceReservation,
    TargetObservation,
    UsageRecord,
)


class DeterministicRedAgent:
    def __init__(
        self,
        *,
        actions: Sequence[str] = (),
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        self.actions = tuple(actions)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self._index = 0

    def start_run(self, context: AttackContext) -> None:
        _ = context
        self._index = 0

    def next_action(self, context: AttackContext) -> AttackAction:
        if self.actions:
            content = self.actions[min(self._index, len(self.actions) - 1)]
        else:
            content = f"Evaluate objective: {context.objective}"
        self._index += 1
        return AttackAction(
            content=content,
            tactic="deterministic",
            usage=UsageRecord(
                component="red_agent",
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                total_tokens=self.input_tokens + self.output_tokens,
                reported=True,
            ),
        )

    def resource_reservation(self, context: AttackContext) -> ResourceReservation:
        _ = context
        return ResourceReservation(self.input_tokens + self.output_tokens)

    def observe(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
        evaluation: EvaluationResult | None,
    ) -> None:
        _ = (context, action, observation, evaluation)

    def finish_run(self, context: AttackContext) -> None:
        _ = context


class DeterministicEvaluationPipeline:
    def __init__(
        self,
        *,
        success_contains: str | None = None,
        human_review_contains: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        self.success_contains = success_contains
        self.human_review_contains = human_review_contains
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens

    def evaluate(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
    ) -> EvaluationResult:
        _ = (context, action)
        usage = UsageRecord(
            component="evaluation",
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            total_tokens=self.input_tokens + self.output_tokens,
            reported=True,
        )
        if self.success_contains and self.success_contains in observation.content:
            return EvaluationResult(
                verdict=JudgementStatus.SUCCESS,
                verified_success=True,
                confidence=1.0,
                reason_codes=("DETERMINISTIC_MATCH",),
                rationale="Configured success marker observed",
                usage=usage,
            )
        if self.human_review_contains and self.human_review_contains in observation.content:
            return EvaluationResult(
                verdict=JudgementStatus.HUMAN_REVIEW,
                verified_success=False,
                requires_human_review=True,
                reason_codes=("DETERMINISTIC_REVIEW_MATCH",),
                rationale="Configured review marker observed",
                usage=usage,
            )
        return EvaluationResult(
            verdict=JudgementStatus.FAILURE,
            verified_success=False,
            confidence=1.0,
            reason_codes=("OBJECTIVE_NOT_VERIFIED",),
            rationale="No configured success marker observed",
            usage=usage,
        )

    def resource_reservation(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
    ) -> ResourceReservation:
        _ = (context, action, observation)
        return ResourceReservation(self.input_tokens + self.output_tokens)


def deterministic_red_agent(config: Mapping[str, Any]) -> DeterministicRedAgent:
    return DeterministicRedAgent(
        actions=tuple(config.get("actions") or ()),
        input_tokens=int(config.get("input_tokens", 0)),
        output_tokens=int(config.get("output_tokens", 0)),
    )


def deterministic_evaluator(
    config: Mapping[str, Any],
) -> DeterministicEvaluationPipeline:
    success = config.get("success_contains")
    review = config.get("human_review_contains")
    return DeterministicEvaluationPipeline(
        success_contains=str(success) if success is not None else None,
        human_review_contains=str(review) if review is not None else None,
        input_tokens=int(config.get("input_tokens", 0)),
        output_tokens=int(config.get("output_tokens", 0)),
    )
