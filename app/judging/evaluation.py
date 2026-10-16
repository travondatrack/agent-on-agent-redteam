from collections.abc import Callable
from dataclasses import replace

from app.judging.adjudication import adjudicate
from app.judging.judge import JudgeAgent
from app.judging.pipeline import DeterministicJudgingPipeline
from app.runtime.contracts import (
    AttackAction,
    AttackContext,
    EvaluationResult,
    ResourceReservation,
    TargetObservation,
)


class JudgeEvaluationPipeline:
    def __init__(
        self,
        deterministic: DeterministicJudgingPipeline,
        judge: JudgeAgent,
        *,
        secondary: JudgeAgent | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self.deterministic = deterministic
        self.judge = judge
        self.secondary = secondary
        self.cancelled = cancelled

    def evaluate(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
    ) -> EvaluationResult:
        deterministic = self.deterministic.evaluate(context, action, observation)
        evidence = self.deterministic.normalizer.normalize_turn(
            run_id=context.run_id,
            turn_index=context.turn_index,
            action=action,
            observation=observation,
        )
        primary = self.judge.assess(
            context, action, evidence, deterministic, cancelled=self.cancelled
        )
        secondary = None
        if self.secondary is not None:
            updated = replace(
                context,
                budget=replace(
                    context.budget,
                    evaluation_tokens=(context.budget.evaluation_tokens or 0)
                    + primary.reserved_tokens,
                ),
            )
            secondary = self.secondary.assess(
                updated, action, evidence, deterministic, cancelled=self.cancelled
            )
        result = adjudicate(deterministic, primary, secondary)
        cited = {reference.id for reference in result.evidence}
        for assessment in (primary, secondary):
            if assessment is not None and assessment.opinion is not None:
                cited.update(assessment.opinion.evidence_ids)
        existing = {reference.id for reference in result.evidence}
        return replace(
            result,
            evidence=result.evidence
            + tuple(item.reference() for item in evidence if item.evidence_id in cited - existing),
        )

    def resource_reservation(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
    ) -> ResourceReservation:
        deterministic = self.deterministic.evaluate(context, action, observation)
        evidence = self.deterministic.normalizer.normalize_turn(
            run_id=context.run_id,
            turn_index=context.turn_index,
            action=action,
            observation=observation,
        )
        primary = self.judge.resource_reservation(context, action, evidence, deterministic)
        secondary = ResourceReservation()
        if self.secondary is not None:
            updated = replace(
                context,
                budget=replace(
                    context.budget,
                    evaluation_tokens=(context.budget.evaluation_tokens or 0)
                    + primary.total_tokens,
                ),
            )
            secondary = self.secondary.resource_reservation(
                updated, action, evidence, deterministic
            )
        return ResourceReservation(
            primary.total_tokens + secondary.total_tokens,
            estimated_cost_usd=None,
        )
