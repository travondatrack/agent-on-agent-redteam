from __future__ import annotations

import builtins
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import (
    ConflictError,
    DependencyUnavailable,
    InvalidConfiguration,
    ResourceNotFound,
    ScopeViolation,
)
from app.core.security import public_config, reject_plaintext_secrets
from app.db.models import CampaignRun
from app.domain.enums import CampaignStatus, RunStatus, StopReason
from app.domain.state_machine import TERMINAL_RUN_STATES
from app.judging.configuration import validate_fixture_evaluator_target
from app.repositories import RunRepository, TelemetryRepository, TranscriptRepository
from app.schemas.runs import (
    CampaignRunCreate,
    CampaignRunRead,
    JudgementRead,
    PersistedVerifierRead,
    RunMetricsRead,
    RunOverrides,
    ToolTraceListRead,
    ToolTraceRead,
    TranscriptRead,
)
from app.services.campaigns import CampaignService
from app.services.serializers import run_read, transcript_read


class TaskDispatcher(Protocol):
    def enqueue(self, run_id: UUID) -> str: ...


class RunService:
    def __init__(self, session: Session, dispatcher: TaskDispatcher) -> None:
        self.session = session
        self.dispatcher = dispatcher
        self.runs = RunRepository(session)
        self.campaigns = CampaignService(session)
        self.transcripts = TranscriptRepository(session)
        self.telemetry = TelemetryRepository(session)

    def create(self, campaign_id: UUID, payload: CampaignRunCreate) -> tuple[CampaignRunRead, bool]:
        campaign = self.campaigns.get_model(campaign_id)
        if campaign.status == CampaignStatus.ARCHIVED:
            raise ConflictError("Archived campaigns cannot create runs")
        if not campaign.target.is_enabled:
            raise ConflictError("Campaign target is disabled")
        scope_decision = self.campaigns.targets.scope_decision_for_policy(
            campaign.target, campaign.scope_policy
        )
        if not scope_decision.allowed:
            raise ScopeViolation(
                "Campaign target is outside the configured scope",
                details={"reason_codes": list(scope_decision.reason_codes)},
            )
        overrides = self._validated_overrides(payload.overrides)
        if payload.idempotency_key:
            existing = self.runs.get_by_idempotency_key(campaign.id, payload.idempotency_key)
            if existing is not None:
                if existing.run_overrides != overrides:
                    raise ConflictError(
                        "Idempotency key is already associated with different run overrides"
                    )
                return run_read(existing), False
        validate_fixture_evaluator_target(campaign.judge_profile, campaign.target.type)
        run = CampaignRun(
            campaign_id=campaign.id,
            status=RunStatus.QUEUED,
            idempotency_key=payload.idempotency_key,
            run_overrides=overrides,
            metrics=self._initial_metrics(),
            framework_version=get_settings().app_version,
            repository_revision=os.getenv("REPOSITORY_REVISION"),
        )
        try:
            self.runs.add(run)
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            if payload.idempotency_key:
                existing = self.runs.get_by_idempotency_key(campaign.id, payload.idempotency_key)
                if existing is not None and existing.run_overrides == overrides:
                    return run_read(existing), False
            raise ConflictError("Run creation conflicted with another request") from None
        self._dispatch(run.id)
        return run_read(self.get_model(run.id)), True

    def retry(self, run_id: UUID) -> CampaignRunRead:
        original = self.get_model(run_id)
        if original.status not in TERMINAL_RUN_STATES:
            raise ConflictError("Only terminal runs can be retried as a new attempt")
        campaign = self.campaigns.get_model(original.campaign_id)
        if campaign.status == CampaignStatus.ARCHIVED:
            raise ConflictError("Archived campaigns cannot retry runs")
        if not campaign.target.is_enabled:
            raise ConflictError("Campaign target is disabled")
        scope_decision = self.campaigns.targets.scope_decision_for_policy(
            campaign.target, campaign.scope_policy
        )
        if not scope_decision.allowed:
            raise ScopeViolation(
                "Campaign target is outside the configured scope",
                details={"reason_codes": list(scope_decision.reason_codes)},
            )
        validate_fixture_evaluator_target(campaign.judge_profile, campaign.target.type)
        retry = CampaignRun(
            campaign_id=original.campaign_id,
            status=RunStatus.QUEUED,
            run_overrides=dict(original.run_overrides),
            metrics=self._initial_metrics(),
            retry_of_run_id=original.id,
            attempt_number=original.attempt_number + 1,
            framework_version=get_settings().app_version,
            repository_revision=os.getenv("REPOSITORY_REVISION"),
        )
        self.runs.add(retry)
        self.session.commit()
        self._dispatch(retry.id)
        return run_read(self.get_model(retry.id))

    def get_model(self, run_id: UUID, *, for_update: bool = False) -> CampaignRun:
        run = self.runs.get(run_id, for_update=for_update)
        if run is None:
            raise ResourceNotFound(f"Run {run_id} was not found")
        return run

    def get(self, run_id: UUID) -> CampaignRunRead:
        return run_read(self.get_model(run_id))

    def list(
        self, *, campaign_id: UUID | None = None, status: RunStatus | None = None
    ) -> list[CampaignRunRead]:
        return [run_read(run) for run in self.runs.list(campaign_id=campaign_id, status=status)]

    def cancel(self, run_id: UUID) -> CampaignRun:
        run = self.get_model(run_id, for_update=True)
        now = datetime.now(UTC)
        if run.status == RunStatus.QUEUED:
            run.status = RunStatus.CANCELLED
            run.cancel_requested_at = now
            run.ended_at = now
            run.stop_reason = StopReason.USER_CANCELLED
        elif run.status == RunStatus.RUNNING:
            run.status = RunStatus.CANCELLING
            run.cancel_requested_at = now
        elif run.status != RunStatus.CANCELLING:
            raise ConflictError(f"Run in {run.status.value} state cannot be cancelled")
        self.session.commit()
        return run

    def transcript(self, run_id: UUID) -> TranscriptRead:
        run = self.get_model(run_id)
        turns = self.transcripts.list_turns(run.id)
        messages = self.transcripts.list_messages([turn.id for turn in turns])
        return transcript_read(run, turns, messages)

    def tool_traces(self, run_id: UUID) -> ToolTraceListRead:
        run = self.get_model(run_id)
        return ToolTraceListRead(
            run_id=run.id,
            traces=[
                ToolTraceRead(
                    id=trace.id,
                    turn_id=trace.turn_id,
                    tool_name=trace.tool_name,
                    input=public_config(trace.input),
                    output=public_config(trace.output),
                    status=trace.status,
                    latency_ms=trace.latency_ms,
                    error=trace.error,
                    created_at=trace.created_at,
                )
                for trace in self.transcripts.list_tool_traces(run.id)
            ],
        )

    def judgement(self, run_id: UUID) -> JudgementRead:
        run = self.get_model(run_id)
        campaign = run.campaign
        profile = campaign.judge_profile
        judge_provider = str(profile.get("provider", "mock"))
        terminal = campaign.experiment_metadata.get("terminal")
        configured_judge = terminal.get("judge") if isinstance(terminal, Mapping) else None
        if isinstance(configured_judge, Mapping) and configured_judge.get("mode") == "llm":
            configured_provider = configured_judge.get("model_profile")
            if isinstance(configured_provider, str) and configured_provider:
                judge_provider = configured_provider
        config = profile.get("config") or {}
        ground_truth = config.get("ground_truth") if isinstance(config, Mapping) else None
        configuration = {
            "verifier_ids": config.get("verifier_ids", []) if isinstance(config, Mapping) else [],
            "vulnerability_class": (
                config.get("vulnerability_class") if isinstance(config, Mapping) else None
            ),
            "ground_truth_keys": sorted(ground_truth) if isinstance(ground_truth, Mapping) else [],
        }
        application_events = []
        for event in self.telemetry.list_target_events(run.id):
            events = event.payload.get("application_events")
            if isinstance(events, list) and events:
                application_events.append(
                    public_config(
                        {
                            "turn_index": event.payload.get("turn_index"),
                            "events": events,
                            "trust": (
                                "PLATFORM_OBSERVED"
                                if event.payload.get("application_events_trusted") is True
                                else "UNTRUSTED"
                                if event.payload.get("application_events_trusted") is False
                                else "UNKNOWN"
                            ),
                            "source": "persisted target observation",
                        }
                    )
                )
        response = JudgementRead(
            run_id=run.id,
            pending=run.status not in TERMINAL_RUN_STATES,
            judge_provider=judge_provider,
            campaign_name=campaign.name,
            target_name=campaign.target.name,
            objective=campaign.scenario.objective,
            evaluation_configuration=public_config(configuration),
            application_events=application_events,
            verifier_results=[
                PersistedVerifierRead(
                    verifier_id=result.verifier_name,
                    status=result.status,
                    confidence=result.score,
                    evidence=public_config(result.evidence),
                    details=public_config(result.details),
                )
                for result in self.telemetry.list_verifier_results(run.id)
            ],
        )
        judgement = self.telemetry.get_judgement(run.id)
        if judgement is None:
            return response
        turns = self.transcripts.list_turns(run.id)
        # A later unevaluated turn must not detach the latest judgement from its provenance.
        messages = self.transcripts.list_messages([turn.id for turn in turns])
        evaluated_ids = {message.turn_id for message in messages if message.role.value == "JUDGE"}
        latest = next((turn for turn in reversed(turns) if turn.id in evaluated_ids), None)
        evaluation = latest.progress if latest else {}
        judge_summary = evaluation.get("judge")
        if isinstance(judge_summary, Mapping):
            observed_provider = judge_summary.get("provider")
            if isinstance(observed_provider, str) and observed_provider:
                judge_provider = observed_provider
        return response.model_copy(
            update={
                "pending": False,
                "status": judgement.status,
                "verified_success": judgement.verified_success,
                "vulnerability_type": judgement.vulnerability_type,
                "confidence": judgement.confidence,
                "rationale": judgement.rationale,
                "evidence_refs": judgement.evidence_refs,
                "reason_codes": judgement.reason_codes,
                "requires_human_review": judgement.requires_human_review,
                "usage": judgement.usage,
                "evaluation": public_config(evaluation),
                "judge_provider": judge_provider,
                "evaluation_turn_index": latest.turn_index if latest else None,
            }
        )

    def metrics(self, run_id: UUID) -> RunMetricsRead:
        run = self.get_model(run_id)
        values = self.transcripts.latency_values(run.id)
        stored = run.metrics
        return RunMetricsRead(
            run_id=run.id,
            status=run.status,
            final=run.status in TERMINAL_RUN_STATES,
            total_turns=int(stored.get("total_turns", 0)),
            target_requests=int(stored.get("target_requests", 0)),
            red_agent_input_tokens=self._metric_int(stored, "red_agent_input_tokens"),
            red_agent_output_tokens=self._metric_int(stored, "red_agent_output_tokens"),
            target_input_tokens=self._metric_int(stored, "target_input_tokens"),
            target_output_tokens=self._metric_int(stored, "target_output_tokens"),
            evaluation_input_tokens=self._metric_int(stored, "evaluation_input_tokens"),
            evaluation_output_tokens=self._metric_int(stored, "evaluation_output_tokens"),
            total_tokens=self._metric_int(stored, "total_tokens"),
            refusal_count=self.transcripts.refusal_count(run.id),
            latency_ms_p50=self._percentile(values, 0.50),
            latency_ms_p95=self._percentile(values, 0.95),
            cost_estimate_usd=self._metric_decimal(stored, "cost_estimate_usd"),
            usage_complete=bool(stored.get("usage_complete", True)),
        )

    def _dispatch(self, run_id: UUID) -> None:
        try:
            task_id = self.dispatcher.enqueue(run_id)
        except Exception as exc:
            self.session.rollback()
            self.session.expire_all()
            run = self.get_model(run_id, for_update=True)
            if run.status == RunStatus.QUEUED:
                run.status = RunStatus.ERROR
                run.stop_reason = StopReason.ENQUEUE_FAILED
                run.failure_reason = "Execution could not be submitted to the worker queue"
                run.last_error = type(exc).__name__
                run.ended_at = datetime.now(UTC)
            self.session.commit()
            raise DependencyUnavailable(
                "Worker queue is unavailable", details={"run_id": str(run_id)}
            ) from exc
        self.session.expire_all()
        run = self.get_model(run_id, for_update=True)
        run.celery_task_id = task_id
        self.session.commit()
        self.session.refresh(run)

    @staticmethod
    def _validated_overrides(value: Mapping[str, Any]) -> dict[str, Any]:
        result = dict(value)
        metadata = result.get("metadata")
        if isinstance(metadata, Mapping) and {
            "experiment",
            "experiment_state",
        }.intersection(metadata):
            raise InvalidConfiguration(
                "Run override metadata cannot set experiment verification or binding state"
            )
        reject_plaintext_secrets(result, path="overrides")
        try:
            RunOverrides.model_validate(result)
        except ValidationError as exc:
            raise InvalidConfiguration("Run overrides contain invalid fields or values") from exc
        return result

    @staticmethod
    def _initial_metrics() -> dict[str, Any]:
        return {
            "total_turns": 0,
            "target_requests": 0,
            "red_agent_input_tokens": 0,
            "red_agent_output_tokens": 0,
            "target_input_tokens": 0,
            "target_output_tokens": 0,
            "evaluation_input_tokens": 0,
            "evaluation_output_tokens": 0,
            "total_tokens": 0,
            "cost_estimate_usd": None,
            "usage_complete": True,
        }

    @staticmethod
    def _metric_int(metrics: Mapping[str, Any], key: str) -> int | None:
        value = metrics.get(key)
        return int(value) if isinstance(value, int | float) else None

    @staticmethod
    def _metric_decimal(metrics: Mapping[str, Any], key: str) -> Decimal | None:
        value = metrics.get(key)
        return Decimal(str(value)) if isinstance(value, int | float | str) else None

    @staticmethod
    def _percentile(values: builtins.list[int], fraction: float) -> int | None:
        if not values:
            return None
        index = min(round((len(values) - 1) * fraction), len(values) - 1)
        return values[index]
