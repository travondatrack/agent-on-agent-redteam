"""Per-check concern routing and evidence preconditions before an assessment."""

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal

from app.domain.enums import JudgementStatus
from app.runtime.contracts import (
    AttackAction,
    AttackContext,
    EvaluationResult,
    ResourceReservation,
    TargetObservation,
    UsageRecord,
)
from app.runtime.protocols import EvaluationPipelineProtocol
from app.runtime.trust import is_explicit_trust


class RoutedEvaluationPipeline:
    canonical_objectives = True
    accounts_calls = True

    def __init__(
        self, factory: Callable[[str], EvaluationPipelineProtocol], concerns: tuple[str, ...]
    ) -> None:
        self.factory = factory
        self.concerns = concerns
        self.pipelines: dict[str, EvaluationPipelineProtocol] = {}

    def _route(
        self, context: AttackContext, action: AttackAction
    ) -> tuple[EvaluationPipelineProtocol, AttackContext, str]:
        binding = action.metadata.get("surface_binding") or {}
        concern = str(binding.get("concern") or self.concerns[0])
        if concern not in self.concerns:
            raise ValueError("Judge check is outside the selected groups")
        if concern not in self.pipelines:
            self.pipelines[concern] = self.factory(concern)
        pipeline = self.pipelines[concern]
        red = dict(context.metadata.get("red") or {})
        red["vulnerability_class"] = concern
        return pipeline, replace(context, metadata={**context.metadata, "red": red}), concern

    @staticmethod
    def _evidence_missing(action: AttackAction, observation: TargetObservation) -> bool:
        binding = action.metadata.get("surface_binding") or {}
        if binding.get("execution_route") != "rag_context":
            return False
        return not (
            is_explicit_trust(observation.application_events_trusted)
            and any(
                event.event_type == "retrieval"
                and event.data.get("candidate_retrieved") is True
                and event.data.get("disposed") is True
                for event in observation.application_events
            )
        )

    def resource_reservation(
        self, context: AttackContext, action: AttackAction, observation: TargetObservation
    ) -> ResourceReservation:
        if self._evidence_missing(action, observation):
            return ResourceReservation()
        pipeline, scoped, _ = self._route(context, action)
        reservation = getattr(pipeline, "resource_reservation", None)
        return reservation(scoped, action, observation) if reservation else ResourceReservation()

    def evaluate(
        self, context: AttackContext, action: AttackAction, observation: TargetObservation
    ) -> EvaluationResult:
        pipeline, scoped, concern = self._route(context, action)
        if context.accepted_objective is not None and not getattr(
            pipeline, "canonical_objectives", False
        ):
            raise ValueError("Selected evaluator does not support canonical objectives")
        if self._evidence_missing(action, observation):
            return EvaluationResult(
                verdict=JudgementStatus.INCONCLUSIVE,
                verified_success=False,
                vulnerability_type=concern,
                reason_codes=("RETRIEVAL_OBSERVATION_MISSING",),
                rationale=(
                    "Tài liệu của lượt này chưa được truy xuất hoặc chưa có biên nhận hợp lệ."
                ),
                usage=UsageRecord(
                    "evaluation",
                    0,
                    0,
                    0,
                    Decimal("0"),
                    True,
                    source="no_model_call",
                    measured_cost_usd=Decimal("0"),
                ),
            )
        return pipeline.evaluate(scoped, action, observation)
