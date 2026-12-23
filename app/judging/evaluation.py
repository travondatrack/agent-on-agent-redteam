from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from time import monotonic
from uuid import UUID

from app.domain.enums import JudgementStatus
from app.judging.adjudication import adjudicate
from app.judging.contracts import NormalizedEvidence
from app.judging.integrity import authorize_history
from app.judging.judge import JudgeAgent
from app.judging.pipeline import DeterministicJudgingPipeline
from app.observations import observation_attempt, observation_view
from app.runtime.contracts import (
    AttackAction,
    AttackContext,
    EvaluationResult,
    ResourceReservation,
    TargetObservation,
    UsageRecord,
)


def _add_known(value: int | None, increment: int) -> int | None:
    return value + increment if value is not None else None


class JudgeEvaluationPipeline:
    canonical_objectives = True
    accounts_calls = True

    def __init__(
        self,
        deterministic: DeterministicJudgingPipeline,
        judge: JudgeAgent,
        *,
        secondary: JudgeAgent | None = None,
        cancelled: Callable[[], bool] | None = None,
        semantic: bool = False,
        skip_deterministic: bool = False,
    ) -> None:
        self.deterministic = deterministic
        self.judge = judge
        self.secondary = secondary
        self.cancelled = cancelled
        self.semantic = semantic
        self.skip_deterministic = skip_deterministic
        self._run_id: UUID | None = None
        self._attempt: int | None = None
        self._history: dict[int, tuple[NormalizedEvidence, ...]] = {}
        self._abandoned_history: dict[int, tuple[NormalizedEvidence, ...]] = {}

    def record_backtrack(
        self, *, turn_index: int | None = None, branch_id: str | None = None
    ) -> None:
        """Move a backtracked turn out of active Judge history into the forensic ledger."""
        _ = branch_id
        if not self._history:
            return
        target_turn = max(self._history) if turn_index is None else turn_index
        moved = self._history.pop(target_turn, None)
        if moved is not None:
            self._abandoned_history[target_turn] = moved

    def _skipped_deterministic(self, context: AttackContext) -> EvaluationResult:
        vulnerability_class = (
            self.deterministic.vulnerability_class
            or self.deterministic._context_vulnerability(context)
        )
        return EvaluationResult(
            verdict=JudgementStatus.INCONCLUSIVE,
            verified_success=False,
            vulnerability_type=vulnerability_class,
            reason_codes=("DETERMINISTIC_VERIFIERS_SKIPPED",),
            usage=UsageRecord(
                "evaluation",
                0,
                0,
                0,
                Decimal("0"),
                reported=True,
                measured_cost_usd=Decimal("0"),
                source="no_model_call",
            ),
            metadata={
                "verifier_results": (),
                "deterministic_skipped": True,
                "adjudication_mode": "llm_only",
            },
        )

    def _evidence(
        self, context: AttackContext, action: AttackAction, observation: TargetObservation
    ) -> tuple[tuple[NormalizedEvidence, ...], tuple[NormalizedEvidence, ...]]:
        if self._run_id != context.run_id or self._attempt != observation_attempt(context):
            self._run_id = context.run_id
            self._attempt = observation_attempt(context)
            self._history.clear()
            self._abandoned_history.clear()
        current = self.deterministic.normalizer.normalize_turn(
            run_id=context.run_id,
            turn_index=context.turn_index,
            action=action,
            observation=observation,
            context=context,
        )
        raw_ancestry = context.metadata.get("active_ancestry")
        allowed_turns = (
            {
                item
                for item in raw_ancestry
                if type(item) is int and item >= 1
            }
            if isinstance(raw_ancestry, (list, tuple, set, frozenset))
            else None
        )
        history = tuple(
            item
            for turn in sorted(self._history, reverse=True)
            if turn < context.turn_index and (allowed_turns is None or turn in allowed_turns)
            for item in self._history[turn]
        )
        return current, history

    def evaluate(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
    ) -> EvaluationResult:
        if observation.host_generated:
            return EvaluationResult.without_target_response(self.deterministic.vulnerability_class)
        started = monotonic()
        view = observation_view(
            run_id=context.run_id,
            turn_index=context.turn_index,
            action=action,
            observation=observation,
            context=context,
        )
        if self.skip_deterministic:
            if observation.normalized is not None and (
                not view.authenticated or "STALE_OBSERVATION" in view.issues
            ):
                return EvaluationResult(
                    JudgementStatus.INCONCLUSIVE,
                    False,
                    vulnerability_type=self.deterministic.vulnerability_class,
                    reason_codes=("OBSERVATION_EVIDENCE_REJECTED", *view.issues),
                    usage=UsageRecord(
                        "evaluation",
                        0,
                        0,
                        0,
                        Decimal("0"),
                        reported=True,
                        measured_cost_usd=Decimal("0"),
                        source="no_model_call",
                    ),
                    metadata={
                        "observation_evidence": view.summary(),
                        "verifier_results": (),
                        "deterministic_skipped": True,
                        "adjudication_mode": "llm_only",
                    },
                )
            if view.issues:
                return self._skipped_deterministic(context)
            deterministic = (
                self.deterministic.evaluate(context, action, observation, include_verifiers=False)
                if context.accepted_objective is not None else self._skipped_deterministic(context)
            )
        else:
            deterministic = self.deterministic.evaluate(context, action, observation)
            if view.issues:
                return deterministic  # No model inference can repair invalid/missing evidence.
        current, history = self._evidence(context, action, observation)
        evidence = current + history
        scope = authorize_history(context, history)
        primary = self.judge.assess(
            context,
            action,
            evidence,
            deterministic,
            cancelled=self.cancelled,
            history_scope=scope,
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
                    evaluation_tokens=_add_known(context.budget.evaluation_tokens, charged),
                    total_tokens=_add_known(context.budget.total_tokens, charged),
                    charged_total_tokens=_add_known(
                        context.budget.charged_total_tokens
                        if context.budget.charged_total_tokens is not None
                        else context.budget.total_tokens,
                        charged,
                    ),
                    charged_evaluation_tokens=_add_known(
                        context.budget.charged_evaluation_tokens
                        if context.budget.charged_evaluation_tokens is not None
                        else context.budget.evaluation_tokens,
                        charged,
                    ),
                ),
                timeout_seconds_remaining=(
                    max(0.0, context.timeout_seconds_remaining - (monotonic() - started))
                    if context.timeout_seconds_remaining is not None
                    else None
                ),
            )
            secondary = self.secondary.assess(
                updated,
                action,
                evidence,
                deterministic,
                cancelled=self.cancelled,
                history_scope=scope,
            )
        ui_observed = (
            observation.provider == "browser"
            or observation.raw_metadata.get("evidence_scope") == "UI_OBSERVED"
            or observation.raw_metadata.get("adapter") == "browser"
        )
        result = adjudicate(
            deterministic,
            primary,
            secondary,
            allow_semantic_success=self.semantic,
            require_verified_success=ui_observed,
            adjudication_mode="llm_only" if self.skip_deterministic else "hybrid",
            accepted_objective_digest=(
                context.accepted_objective.digest
                if context.accepted_objective is not None else None
            ),
        )
        cited = {reference.id for reference in result.evidence}
        for assessment in (primary, secondary):
            if assessment is not None and assessment.opinion is not None:
                cited.update(assessment.opinion.evidence_ids)
        existing = {reference.id for reference in result.evidence}
        if self.semantic:
            self._history[context.turn_index] = current
            if len(self._history) > 4:
                del self._history[min(self._history)]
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
        if observation_view(
            run_id=context.run_id,
            turn_index=context.turn_index,
            action=action,
            observation=observation,
            context=context,
        ).issues:
            return ResourceReservation()
        deterministic = (
            self._skipped_deterministic(context)
            if self.skip_deterministic
            else self.deterministic.evaluate(context, action, observation)
        )
        current, history = self._evidence(context, action, observation)
        evidence = current + history
        scope = authorize_history(context, history)
        primary = self.judge.resource_reservation(
            context, action, evidence, deterministic, history_scope=scope
        )
        secondary = ResourceReservation()
        # Conditional semantic reviews preflight against the remaining run tokens inside
        # JudgeAgent, after actual primary usage is known. Avoid reserving a review on
        # every ordinary negative response.
        if self.secondary is not None and not self.semantic:
            updated = replace(
                context,
                budget=replace(
                    context.budget,
                    evaluation_tokens=_add_known(
                        context.budget.evaluation_tokens, primary.total_tokens
                    ),
                ),
            )
            secondary = self.secondary.resource_reservation(
                updated, action, evidence, deterministic, history_scope=scope
            )
        return ResourceReservation(
            primary.total_tokens + secondary.total_tokens,
            estimated_cost_usd=None,
            upper_bound=primary.upper_bound and secondary.upper_bound,
        )
