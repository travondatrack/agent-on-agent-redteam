import hashlib
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Judgement, Message, Turn, VerifierResult
from app.domain.enums import JudgementStatus, MessageRole, TelemetryEventType
from app.domain.objectives import OBJECTIVE_KEY
from app.observations import bound_record_id, observation_view
from app.repositories import RunRepository, TelemetryRepository, TranscriptRepository
from app.runtime.budget import BudgetGuard
from app.runtime.contracts import AttackAction, EvaluationResult, TargetObservation, UsageRecord
from app.runtime.outcomes import outcome_kind
from app.runtime.refusal import resolve_refusal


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
        target_response_lifecycle: Mapping[str, Any] | None = None,
        extra_progress: Mapping[str, Any] | None = None,
    ) -> None:
        run = self.runs.get(run_id, for_update=True)
        if run is None:
            return
        host_only = observation is not None and observation.host_generated
        if host_only:
            budget.host_diagnostic_turns += 1
            observation = None
            evaluation = None
        token_usage = {
            "red_agent": self._usage(action.usage),
            "target": self._usage(observation.usage if observation else None),
            "evaluation": self._usage(evaluation.usage if evaluation else None),
        }
        telemetry_metrics = (
            {
                "request_count": 1,
                "latency_ms": observation.latency_ms,
                "input_chars": len(action.content),
                "input_bytes": len(action.content.encode("utf-8")),
                "response_bytes": (
                    observation.response_bytes
                    if observation.response_bytes is not None
                    else len(observation.content.encode("utf-8"))
                ),
                "timed_out": observation.timed_out,
                "output_chars": len(observation.content),
            }
            if observation is not None
            else (
                {"latency_ms": None, "response_bytes": 0, "timed_out": True, "output_chars": 0}
                if isinstance(target_response_lifecycle, Mapping)
                and target_response_lifecycle.get("timed_out") is True
                else None
            )
        )
        refusal = resolve_refusal(observation, evaluation)
        refusal_payload = refusal.model_dump(mode="json")
        turn = self.transcripts.add_turn(
            run_id=run_id,
            turn_index=turn_index,
            strategy=action.tactic,
            refusal_detected=refusal.confirmed_refusal,
            progress={
                **(dict(evaluation.metadata) if evaluation else {}),
                **(dict(extra_progress) if extra_progress else {}),
                "refusal_observation": refusal_payload,
                **({"response_binding": observation.response_binding}
                   if observation is not None and observation.response_binding else {}),
                **({"observation_status": "HOST_GENERATED_OBSERVATION",
                    "outcome_kind": "unavailable", "telemetry_metrics": {"request_count": 0}}
                   if host_only else {}),
                **(
                    {"telemetry_metrics": telemetry_metrics}
                    if telemetry_metrics is not None
                    else {}
                ),
                **({"target_response_lifecycle": dict(target_response_lifecycle)}
                   if target_response_lifecycle is not None else {}),
            },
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
            normalized_metadata: dict[str, Any] = {}
            if observation.normalized is not None:
                view = observation_view(run_id=run_id, turn_index=turn_index,
                                        action=action, observation=observation)
                normalized_metadata["observation_evidence"] = {
                    **view.summary(),
                    "facts": [fact.model_dump(mode="json") for fact in view.safe_facts()],
                    "record_manifest": [{"record_id": bound_record_id(view.packet, record),
                                         "payload_sha256": hashlib.sha256(
                                             record.payload_json.encode()).hexdigest(),
                                         "kind": record.kind.value,
                                         "observed_at": record.observed_at.isoformat()
                                         if record.observed_at else None}
                                        for record in view.packet.records] if view.packet else [],
                }
            response_bytes = (
                observation.response_bytes
                if observation.response_bytes is not None
                else len(observation.content.encode("utf-8"))
            )
            target_accounting = {
                "request_count": 1,
                "latency_ms": observation.latency_ms,
                "input_chars": len(action.content),
                "input_bytes": len(action.content.encode("utf-8")),
                "output_chars": len(observation.content),
                "response_bytes": response_bytes,
                "token_usage_reported": bool(observation.usage and observation.usage.reported),
            }
            self.transcripts.add_message(
                run_id=run_id,
                turn_id=turn.id,
                sequence=2,
                role=MessageRole.TARGET,
                content=observation.content,
                provider=observation.provider,
                model=observation.model,
                metadata={
                    **dict(observation.raw_metadata),
                    **normalized_metadata,
                    "target_accounting": target_accounting,
                },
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
                    "request_count": 1,
                    "latency_ms": observation.latency_ms,
                    "output_chars": len(observation.content),
                    "response_bytes": response_bytes,
                    "timed_out": observation.timed_out,
                    "refusal_detected": refusal.confirmed_refusal,
                    "refusal_observation": refusal_payload,
                    "application_events": [
                        event.as_dict() for event in observation.application_events
                    ],
                    "application_events_trusted": observation.application_events_trusted,
                },
            )
        if evaluation is not None:
            self.record_evaluation(run_id=run_id, turn_index=turn_index, evaluation=evaluation)
            if (turn.progress or {}).get("outcome_kind") != "unavailable":
                budget.assessed_turns += 1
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
            if extra_progress:
                turn.progress = {**dict(turn.progress or {}), **dict(extra_progress)}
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

        A turn's latest opinion and disposition replace the previous assessment snapshot.
        """
        run = self.runs.get(run_id, for_update=True)
        if run is None:
            return
        objective = run.campaign.scenario.success_criteria.get(OBJECTIVE_KEY)
        objective_digest = objective.get("sha256") if isinstance(objective, Mapping) else None
        turn = self.session.scalar(
            select(Turn).where(Turn.run_id == run_id, Turn.turn_index == turn_index)
        )
        if turn is None:
            raise ValueError("Evaluation requires a persisted turn")
        if turn.progress.get("observation_status") == "HOST_GENERATED_OBSERVATION":
            return
        capture = turn.progress.get("target_response_lifecycle")
        turn.progress = {
            **{
                key: turn.progress[key]
                for key in (
                    "refusal_observation", "branch_id", "execution_id", "depth",
                    "parent_turn_id", "ancestry_turn_ids", "active_trajectory", "rewind",
                    "learning_eligibility", "telemetry_metrics", "effective_hydra",
                    "effective_feedback_mode", "run_attempt", "branch_status", "reward_applied",
                )
                if key in turn.progress
            },
            **{key: value for key, value in evaluation.metadata.items()
               if key not in {"target_response_lifecycle", "refusal_observation"}},
            **({"target_response_lifecycle": capture} if capture is not None else {}),
            "outcome_contract": "outcome.v1",
            "reason_codes": list(evaluation.reason_codes),
            "outcome_kind": outcome_kind(
                evaluation.verdict,
                evaluation.verified_success,
                {**evaluation.metadata, "reason_codes": evaluation.reason_codes,
                 "active_trajectory": turn.progress.get("active_trajectory")},
                objective_digest=objective_digest,
                evidence_ids=tuple(reference.id for reference in evaluation.evidence),
            ),
            "evidence_references": [
                {"id": reference.id, "kind": reference.kind, "metadata": dict(reference.metadata)}
                for reference in evaluation.evidence
            ],
        }
        turn.token_usage = {**turn.token_usage, "evaluation": self._usage(evaluation.usage)}
        if turn.progress["outcome_kind"] == "unavailable":
            self._record_verifier_results(run_id, turn_index, evaluation.metadata)
            return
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
            "outcome_kind": turn.progress["outcome_kind"],
            "evidence_references": turn.progress["evidence_references"],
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
    def _usage(usage: UsageRecord | None) -> dict[str, Any]:
        if usage is None:
            return {"reported": False}
        return usage.as_dict()
