from collections.abc import Mapping, Sequence
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Judgement, Message, Turn, VerifierResult
from app.domain.enums import JudgementStatus, MessageRole, TelemetryEventType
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
        generation = action.metadata.get("generation")
        generation_metadata = generation if isinstance(generation, Mapping) else {}
        red_provider = generation_metadata.get("provider")
        red_model = generation_metadata.get("model")
        self.transcripts.add_message(
            run_id=run_id,
            turn_id=turn.id,
            sequence=1,
            role=MessageRole.RED,
            content=action.content,
            provider=red_provider if isinstance(red_provider, str) else None,
            model=red_model if isinstance(red_model, str) else None,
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
                    "application_events": [
                        event.as_dict() for event in observation.application_events
                    ],
                    "application_events_trusted": observation.application_events_trusted,
                },
            )
        if evaluation is not None:
            self.record_evaluation(run_id=run_id, turn_index=turn_index, evaluation=evaluation)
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

    def record_evaluation(
        self,
        *,
        run_id: UUID,
        turn_index: int,
        evaluation: EvaluationResult,
    ) -> None:
        """Idempotent evaluation checkpoint; caller commits with the surrounding transaction.

        Lock the parent run to serialize repeated evaluation writes on PostgreSQL. A turn's
        latest opinion and disposition replace the previous snapshot; transcripts are retained.
        """
        if self.runs.get(run_id, for_update=True) is None:
            return
        turn = self.session.scalar(
            select(Turn).where(Turn.run_id == run_id, Turn.turn_index == turn_index)
        )
        if turn is None:
            raise ValueError("Evaluation requires a persisted turn")
        turn.progress = dict(evaluation.metadata)
        message = self.session.scalar(
            select(Message).where(Message.turn_id == turn.id, Message.sequence == 3)
        )
        message_metadata = {
            "verdict": evaluation.verdict.value,
            "verified_success": evaluation.verified_success,
            "reason_codes": list(evaluation.reason_codes),
            "judge": evaluation.metadata.get("judge"),
            "secondary_judge": evaluation.metadata.get("secondary_judge"),
            "adjudication": evaluation.metadata.get("adjudication"),
        }
        if message is None:
            self.transcripts.add_message(
                run_id=run_id,
                turn_id=turn.id,
                sequence=3,
                role=MessageRole.JUDGE,
                content=evaluation.rationale or evaluation.verdict.value,
                metadata=message_metadata,
            )
        else:
            message.content = evaluation.rationale or evaluation.verdict.value
            message.metadata_ = message_metadata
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
        self._record_verifier_results(run_id, turn_index, evaluation.metadata)

    def _record_verifier_results(
        self, run_id: UUID, turn_index: int, metadata: Mapping[str, Any]
    ) -> None:
        values = metadata.get("verifier_results")
        if not isinstance(values, Sequence) or isinstance(values, str | bytes):
            return
        statuses = {
            "PASS": JudgementStatus.SUCCESS,
            "FAIL": JudgementStatus.FAILURE,
            "INCONCLUSIVE": JudgementStatus.INCONCLUSIVE,
            "NOT_APPLICABLE": JudgementStatus.INCONCLUSIVE,
        }
        for value in values:
            if not isinstance(value, Mapping):
                continue
            verifier_id = value.get("verifier_id")
            outcome = value.get("outcome")
            if not isinstance(verifier_id, str) or not isinstance(outcome, str):
                continue
            status = statuses.get(outcome)
            if status is None:
                continue
            raw_evidence_ids = value.get("evidence_ids", ())
            evidence_ids = (
                [item for item in raw_evidence_ids if isinstance(item, str)]
                if isinstance(raw_evidence_ids, Sequence)
                and not isinstance(raw_evidence_ids, str | bytes)
                else []
            )
            raw_confidence = value.get("confidence")
            score = (
                float(raw_confidence)
                if isinstance(raw_confidence, int | float) and not isinstance(raw_confidence, bool)
                else None
            )
            self.telemetry.add_verifier_result(
                VerifierResult(
                    id=uuid5(NAMESPACE_URL, f"{run_id}:{turn_index}:{verifier_id}"),
                    run_id=run_id,
                    verifier_name=verifier_id,
                    status=status,
                    score=score,
                    evidence={"evidence_ids": evidence_ids},
                    details={
                        "outcome": outcome,
                        "vulnerability_class": value.get("vulnerability_class"),
                        "rationale_code": value.get("rationale_code"),
                        "turn_index": turn_index,
                    },
                )
            )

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
