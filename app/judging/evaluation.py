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
            metadata={
                **result.metadata,
                "evidence_manifest": [
                    {
                        "id": item.evidence_id,
                        "kind": item.evidence_type.value,
                        "trust": item.trust.value,
                        "sources": [
                            {
                                "source": source.source.value,
                                "reference": source.source_reference,
                                "turn_index": source.turn_index,
                            }
                            for source in item.provenance
                        ],
                    }
                    for item in evidence
                    if item.evidence_id in cited
                ],
            },
        )

    def resource_reservation(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
    ) -> ResourceReservation:
        _ = (context, action, observation)
        multiplier = 2 if self.secondary is not None else 1
        return ResourceReservation(
            self.judge.limits.max_tokens * multiplier,
            estimated_cost_usd=None,
        )
