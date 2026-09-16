from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models import Judgement
from app.domain.enums import MessageRole, TelemetryEventType
from app.repositories import RunRepository, TelemetryRepository, TranscriptRepository
from app.runtime.budget import BudgetGuard
from app.runtime.contracts import AttackAction, EvaluationResult, TargetObservation, UsageRecord


class TelemetryRecorder:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.runs = RunRepository(session)
        self.transcripts = TranscriptRepository(session)
        self.telemetry = TelemetryRepository(session)

    def event(
        self, run_id: UUID, event_type: TelemetryEventType, payload: dict[str, Any] | None = None
    ) -> None:
        run = self.runs.get(run_id, for_update=True)
        if run is None:
            return
        self.telemetry.append_event(run_id, event_type.value, payload)
        self.session.commit()

    def record_turn(
        self,
        *,
        run_id: UUID,
        turn_index: int,
        action: AttackAction,
        observation: TargetObservation | None,
        evaluation: EvaluationResult | None,
        budget: BudgetGuard,
    ) -> None:
        run = self.runs.get(run_id, for_update=True)
        if run is None:
            return
        token_usage = {
            "red_agent": self._usage(action.usage),
            "target": self._usage(observation.usage if observation else None),
            "evaluation": self._usage(evaluation.usage if evaluation else None),
        }
        turn = self.transcripts.add_turn(
            run_id=run_id,
            turn_index=turn_index,
            strategy=action.tactic,
            refusal_detected=observation.refusal_detected if observation else False,
            progress=dict(evaluation.metadata) if evaluation else {},
            token_usage=token_usage,
            latency_ms=observation.latency_ms if observation else None,
        )
        self.transcripts.add_message(
            run_id=run_id,
            turn_id=turn.id,
            sequence=1,
            role=MessageRole.RED,
            content=action.content,
            metadata=dict(action.metadata),
        )
        self.telemetry.append_event(
            run_id,
            TelemetryEventType.RED_ACTION_CREATED.value,
            {"turn_index": turn_index, "tactic": action.tactic},
        )
        if observation is not None:
            self.transcripts.add_message(
                run_id=run_id,
                turn_id=turn.id,
                sequence=2,
                role=MessageRole.TARGET,
                content=observation.content,
                provider=observation.provider,
                model=observation.model,
                metadata=dict(observation.raw_metadata),
            )
            for interaction in observation.tool_interactions:
                self.transcripts.add_tool_trace(
                    run_id=run_id,
                    turn_id=turn.id,
                    tool_name=interaction.name,
                    input_data=dict(interaction.input),
                    output_data=dict(interaction.output),
                    status=interaction.status,
                    latency_ms=interaction.latency_ms,
                    error=interaction.error,
                )
            self.telemetry.append_event(
                run_id,
                TelemetryEventType.TARGET_RESPONSE_RECEIVED.value,
                {
                    "turn_index": turn_index,
                    "latency_ms": observation.latency_ms,
                    "refusal_detected": observation.refusal_detected,
                    "application_events": list(observation.application_events),
                },
            )
        if evaluation is not None:
            self.transcripts.add_message(
                run_id=run_id,
                turn_id=turn.id,
                sequence=3,
                role=MessageRole.JUDGE,
                content=evaluation.rationale or evaluation.verdict.value,
                metadata={
                    "verdict": evaluation.verdict.value,
                    "verified_success": evaluation.verified_success,
                    "reason_codes": list(evaluation.reason_codes),
                },
            )
            judgement = Judgement(
                run_id=run_id,
                status=evaluation.verdict,
                verified_success=evaluation.verified_success,
                vulnerability_type=evaluation.vulnerability_type,
                confidence=evaluation.confidence,
                rationale=evaluation.rationale,
                evidence_refs=[reference.id for reference in evaluation.evidence],
                reason_codes=list(evaluation.reason_codes),
                requires_human_review=evaluation.requires_human_review,
                usage=self._usage(evaluation.usage),
            )
            self.telemetry.upsert_judgement(judgement)
            self.telemetry.append_event(
                run_id,
                TelemetryEventType.EVALUATION_COMPLETED.value,
                {
                    "turn_index": turn_index,
                    "verdict": evaluation.verdict.value,
                    "verified_success": evaluation.verified_success,
                    "requires_human_review": evaluation.requires_human_review,
                },
            )
        run.metrics = budget.metrics()
        self.session.commit()

    def update_metrics(self, run_id: UUID, budget: BudgetGuard) -> None:
        run = self.runs.get(run_id, for_update=True)
        if run is None:
            return
        run.metrics = budget.metrics()
        self.session.commit()

    @staticmethod
    def _usage(usage: UsageRecord | None) -> dict[str, int | str | bool | None]:
        if usage is None:
            return {"reported": False}
        return {
            "component": usage.component,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "total_tokens": usage.normalized_total(),
            "estimated_cost_usd": (
                str(usage.estimated_cost_usd) if usage.estimated_cost_usd is not None else None
            ),
            "reported": usage.reported,
        }
