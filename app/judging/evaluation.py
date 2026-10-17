from collections.abc import Callable
from dataclasses import replace
from time import monotonic
from uuid import UUID

from app.domain.enums import JudgementStatus
from app.judging.adjudication import adjudicate
from app.judging.contracts import NormalizedEvidence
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
        semantic: bool = False,
    ) -> None:
        self.deterministic = deterministic
        self.judge = judge
        self.secondary = secondary
        self.cancelled = cancelled
        self.semantic = semantic
        self._run_id: UUID | None = None
        self._history: list[tuple[NormalizedEvidence, ...]] = []

    def _evidence(
        self, context: AttackContext, action: AttackAction, observation: TargetObservation
    ) -> tuple[NormalizedEvidence, ...]:
        if self._run_id != context.run_id:
            self._run_id = context.run_id
            self._history.clear()
        current = self.deterministic.normalizer.normalize_turn(
            run_id=context.run_id,
            turn_index=context.turn_index,
            action=action,
            observation=observation,
        )
        if not self.semantic:
            return current
        return current + tuple(item for turn in reversed(self._history) for item in turn)

    def evaluate(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
    ) -> EvaluationResult:
        started = monotonic()
        deterministic = self.deterministic.evaluate(context, action, observation)
        evidence = self._evidence(context, action, observation)
        primary = self.judge.assess(
            context, action, evidence, deterministic, cancelled=self.cancelled
        )
        secondary = None
        review_required = not self.semantic or (
            not deterministic.verified_success
            and primary.opinion is not None
            and primary.opinion.verdict == JudgementStatus.SUCCESS
        )
        if self.secondary is not None and review_required:
            charged = primary.usage.normalized_total()
            if not primary.usage.reported or charged is None:
                charged = primary.reserved_tokens
            updated = replace(
                context,
                budget=replace(
                    context.budget,
                    evaluation_tokens=(context.budget.evaluation_tokens or 0) + charged,
                    total_tokens=(context.budget.total_tokens or 0) + charged,
                ),
                timeout_seconds_remaining=(
                    max(0.0, context.timeout_seconds_remaining - (monotonic() - started))
                    if context.timeout_seconds_remaining is not None
                    else None
                ),
            )
            secondary = self.secondary.assess(
                updated, action, evidence, deterministic, cancelled=self.cancelled
            )
        result = adjudicate(deterministic, primary, secondary, allow_semantic_success=self.semantic)
        cited = {reference.id for reference in result.evidence}
        for assessment in (primary, secondary):
            if assessment is not None and assessment.opinion is not None:
                cited.update(assessment.opinion.evidence_ids)
        existing = {reference.id for reference in result.evidence}
        if self.semantic:
            self._history.append(
                self.deterministic.normalizer.normalize_turn(
                    run_id=context.run_id,
                    turn_index=context.turn_index,
                    action=action,
                    observation=observation,
                )
            )
            del self._history[:-4]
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
        evidence = self._evidence(context, action, observation)
        primary = self.judge.resource_reservation(context, action, evidence, deterministic)
        secondary = ResourceReservation()
        # Conditional semantic reviews preflight against the remaining run tokens inside
        # JudgeAgent, after actual primary usage is known. Avoid reserving a review on
        # every ordinary negative response.
        if self.secondary is not None and not self.semantic:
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
