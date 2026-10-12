from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.db.models import (
    Judgement,
    Message,
    TelemetryEvent,
    ToolTrace,
    Turn,
    VerifierResult,
)
from app.domain.enums import MessageRole


class TranscriptRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add_turn(
        self,
        *,
        run_id: UUID,
        turn_index: int,
        strategy: str | None,
        refusal_detected: bool,
        progress: dict[str, Any],
        token_usage: dict[str, Any],
        latency_ms: int | None,
    ) -> Turn:
        turn = Turn(
            run_id=run_id,
            turn_index=turn_index,
            strategy=strategy,
            refusal_detected=refusal_detected,
            progress=progress,
            token_usage=token_usage,
            latency_ms=latency_ms,
        )
        self.session.add(turn)
        self.session.flush()
        return turn

    def add_message(
        self,
        *,
        run_id: UUID,
        turn_id: UUID,
        sequence: int,
        role: MessageRole,
        content: str,
        provider: str | None = None,
        model: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Message:
        message = Message(
            run_id=run_id,
            turn_id=turn_id,
            sequence=sequence,
            role=role,
            content=content,
            provider=provider,
            model=model,
            metadata_=metadata or {},
        )
        self.session.add(message)
        self.session.flush()
        return message

    def add_tool_trace(
        self,
        *,
        run_id: UUID,
        turn_id: UUID,
        tool_name: str,
        input_data: dict[str, Any],
        output_data: dict[str, Any],
        status: str,
        latency_ms: int | None,
        error: str | None,
    ) -> ToolTrace:
        trace = ToolTrace(
            run_id=run_id,
            turn_id=turn_id,
            tool_name=tool_name,
            input=input_data,
            output=output_data,
            status=status,
            latency_ms=latency_ms,
            error=error,
        )
        self.session.add(trace)
        self.session.flush()
        return trace

    def list_turns(self, run_id: UUID) -> list[Turn]:
        return list(
            self.session.scalars(
                select(Turn).where(Turn.run_id == run_id).order_by(Turn.turn_index)
            )
        )

    def list_messages(self, turn_ids: Sequence[UUID]) -> list[Message]:
        if not turn_ids:
            return []
        return list(
            self.session.scalars(
                select(Message)
                .where(Message.turn_id.in_(turn_ids))
                .order_by(Message.turn_id, Message.sequence)
            )
        )

    def list_tool_traces(self, run_id: UUID) -> list[ToolTrace]:
        return list(
            self.session.scalars(
                select(ToolTrace)
                .where(ToolTrace.run_id == run_id)
                .order_by(ToolTrace.created_at, ToolTrace.id)
            )
        )

    def latency_values(self, run_id: UUID) -> list[int]:
        return list(
            self.session.scalars(
                select(Turn.latency_ms)
                .where(Turn.run_id == run_id, Turn.latency_ms.is_not(None))
                .order_by(Turn.latency_ms)
            )
        )

    def refusal_count(self, run_id: UUID) -> int:
        return int(
            self.session.scalar(
                select(func.count(Turn.id)).where(
                    Turn.run_id == run_id, Turn.refusal_detected.is_(True)
                )
            )
            or 0
        )


class TelemetryRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def append_event(
        self, run_id: UUID, event_type: str, payload: dict[str, Any] | None = None
    ) -> TelemetryEvent:
        sequence = (
            int(
                self.session.scalar(
                    select(func.coalesce(func.max(TelemetryEvent.sequence), 0)).where(
                        TelemetryEvent.run_id == run_id
                    )
                )
                or 0
            )
            + 1
        )
        event = TelemetryEvent(
            run_id=run_id,
            event_type=event_type,
            sequence=sequence,
            payload=payload or {},
        )
        self.session.add(event)
        self.session.flush()
        return event

    def upsert_judgement(self, judgement: Judgement) -> Judgement:
        existing = self.session.scalar(
            select(Judgement).where(Judgement.run_id == judgement.run_id)
        )
        if existing is None:
            self.session.add(judgement)
            self.session.flush()
            return judgement
        for attribute in (
            "status",
            "verified_success",
            "vulnerability_type",
            "confidence",
            "rationale",
            "evidence_refs",
            "reason_codes",
            "requires_human_review",
            "usage",
        ):
            setattr(existing, attribute, getattr(judgement, attribute))
        self.session.flush()
        return existing

    def get_judgement(self, run_id: UUID) -> Judgement | None:
        return self.session.scalar(select(Judgement).where(Judgement.run_id == run_id))

    def clear_judgement(self, run_id: UUID) -> None:
        self.session.execute(delete(Judgement).where(Judgement.run_id == run_id))

    def add_verifier_result(self, result: VerifierResult) -> VerifierResult:
        if result.id is not None:
            existing = self.session.get(VerifierResult, result.id)
            if existing is not None:
                existing.status = result.status
                existing.score = result.score
                existing.evidence = result.evidence
                existing.details = result.details
                self.session.flush()
                return existing
        self.session.add(result)
        self.session.flush()
        return result

    def list_verifier_results(self, run_id: UUID) -> list[VerifierResult]:
        return list(
            self.session.scalars(
                select(VerifierResult)
                .where(VerifierResult.run_id == run_id)
                .order_by(VerifierResult.created_at, VerifierResult.id)
            )
        )

    def list_target_events(self, run_id: UUID) -> list[TelemetryEvent]:
        return list(
            self.session.scalars(
                select(TelemetryEvent)
                .where(
                    TelemetryEvent.run_id == run_id,
                    TelemetryEvent.event_type == "TARGET_RESPONSE_RECEIVED",
                )
                .order_by(TelemetryEvent.sequence)
            )
        )
