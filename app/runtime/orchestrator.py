import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from threading import Event, Thread
from typing import TypeVar, cast
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import InvalidStateTransition, ScopeViolation
from app.db.models import CampaignRun
from app.domain.enums import JudgementStatus, RunStatus, StopReason, TelemetryEventType
from app.model_clients.errors import ModelClientError
from app.red.errors import ActionRejected
from app.repositories import RunRepository
from app.runtime.budget import BudgetExhaustion, BudgetGuard, BudgetLimits
from app.runtime.contracts import AttackContext, ResourceReservation, UsageRecord
from app.runtime.dependencies import RuntimeDependencyFactory
from app.runtime.lifecycle import (
    ExecutionLeaseManager,
    LeaseAcquisition,
    RunLifecycleManager,
)
from app.schemas.runs import RunOverrides
from app.targets.errors import TargetSessionError, TargetTimeoutError
from app.telemetry import TelemetryRecorder

logger = logging.getLogger(__name__)
LimitValue = TypeVar("LimitValue")


class ExecutionDisposition(StrEnum):
    COMPLETED = "COMPLETED"
    DUPLICATE = "DUPLICATE"
    DEFERRED = "DEFERRED"


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    disposition: ExecutionDisposition
    status: RunStatus


class ExecutionDeferred(Exception):
    """Campaign capacity requires the queue task to retry later."""


class RunOrchestrator:
    def __init__(
        self,
        session: Session,
        *,
        dependency_factory: RuntimeDependencyFactory | None = None,
        lease_seconds: int | None = None,
        initial_usage: UsageRecord | None = None,
    ) -> None:
        settings = get_settings()
        self.session = session
        self.runs = RunRepository(session)
        self.dependencies = dependency_factory or RuntimeDependencyFactory()
        self.leases = ExecutionLeaseManager(
            session, lease_seconds=lease_seconds or settings.execution_lease_seconds
        )
        self.lifecycle = RunLifecycleManager(session)
        self.telemetry = TelemetryRecorder(session)
        self.initial_usage = initial_usage

    def execute(self, run_id: UUID, *, owner_token: str | None = None) -> ExecutionOutcome:
        owner = owner_token or secrets.token_hex(16)
        lease = self.leases.acquire(run_id, owner)
        if lease.outcome == LeaseAcquisition.CAMPAIGN_AT_CAPACITY:
            raise ExecutionDeferred("Campaign parallelism limit is currently reached")
        if lease.outcome != LeaseAcquisition.ACQUIRED:
            return ExecutionOutcome(ExecutionDisposition.DUPLICATE, lease.status)
        budget = None
        components = None
        latest_context = None
        heartbeat_stop = Event()
        heartbeat = Thread(
            target=self._keep_lease_alive, args=(run_id, owner, heartbeat_stop), daemon=True
        )
        try:
            heartbeat.start()
            self.telemetry.event(run_id, TelemetryEventType.RUN_STARTED)
            run = self.runs.get(run_id)
            assert run is not None
            campaign = run.campaign
            RunOverrides.model_validate(run.run_overrides)
            budget = BudgetGuard(self._budget_limits(run))
            if self.initial_usage is not None:
                budget.record_usage(self.initial_usage)
                self.telemetry.update_metrics(run_id, budget)
            timeout = min(
                float(
                    run.run_overrides.get(
                        "target_request_timeout_seconds",
                        get_settings().model_request_timeout_seconds,
                    )
                ),
                self._limit(run, "timeout_seconds", campaign.timeout_seconds),
            )
            latest_context = self._context(run, budget, turn_index=1)
            components = self.dependencies.create(campaign, target_request_timeout_seconds=timeout)
            components.target_session.open()
            self.telemetry.event(run_id, TelemetryEventType.TARGET_OPENED)
            components.red_agent.start_run(latest_context)
            while True:
                current_status = self.leases.status(run_id)
                if current_status == RunStatus.CANCELLING:
                    return self._cancel(run_id, owner)
                preflight = budget.exhaustion()
                if preflight is not None:
                    return self._stop_for_budget(run_id, owner, preflight, budget)
                turn_index = budget.turns_used + 1
                latest_context = self._context(
                    run,
                    budget,
                    turn_index=turn_index,
                    target_session_state=components.target_session.capabilities.supports_session_state,
                )
                reservation = self._reservation(components.red_agent, latest_context)
                preflight = budget.preflight("red_agent", reservation)
                if preflight is not None:
                    return self._stop_for_budget(run_id, owner, preflight, budget)
                self.telemetry.event(
                    run_id,
                    TelemetryEventType.TURN_STARTED,
                    {"turn_index": turn_index},
                )
                try:
                    action = components.red_agent.next_action(latest_context)
                except ActionRejected as exc:
                    budget.record_usage(exc.usage)
                    status = {
                        StopReason.TOKEN_LIMIT: RunStatus.BUDGET_EXHAUSTED,
                        StopReason.TIMEOUT: RunStatus.TIMEOUT,
                        StopReason.USER_CANCELLED: RunStatus.CANCELLED,
                        StopReason.MODEL_ERROR: RunStatus.ERROR,
                    }.get(
                        exc.stop_reason or StopReason.EVALUATION_UNAVAILABLE, RunStatus.INCONCLUSIVE
                    )
                    return self._terminal(
                        run_id,
                        owner,
                        status,
                        exc.stop_reason,
                        budget,
                        failure_reason=exc.reason,
                        red_decision=exc.metadata,
                    )
                except ModelClientError as exc:
                    logger.error(
                        "Attacker model request failed run_id=%s error_type=%s",
                        run_id,
                        type(exc).__name__,
                    )
                    return self._fail(
                        run_id,
                        owner,
                        StopReason.MODEL_ERROR,
                        "Attacker model request failed",
                        budget,
                        error_type=self._safe_error_code(exc),
                    )
                budget.record_usage(action.usage)
                exhaustion = budget.exhaustion()
                if exhaustion is not None and exhaustion.stop_reason in {
                    StopReason.TOKEN_LIMIT,
                    StopReason.COST_LIMIT,
                    StopReason.TIMEOUT,
                }:
                    budget.record_turn()
                    self.telemetry.record_turn(
                        run_id=run_id,
                        turn_index=turn_index,
                        action=action,
                        observation=None,
                        evaluation=None,
                        budget=budget,
                    )
                    return self._stop_for_budget(run_id, owner, exhaustion, budget)
                target_reservation = self._reservation(components.target_session, action)
                if self.leases.status(run_id) == RunStatus.CANCELLING:
                    budget.record_turn()
                    self.telemetry.record_turn(
                        run_id=run_id,
                        turn_index=turn_index,
                        action=action,
                        observation=None,
                        evaluation=None,
                        budget=budget,
                    )
                    return self._cancel(run_id, owner)
                preflight = budget.preflight("target", target_reservation)
                if preflight is not None:
                    budget.record_turn()
                    self.telemetry.record_turn(
                        run_id=run_id,
                        turn_index=turn_index,
                        action=action,
                        observation=None,
                        evaluation=None,
                        budget=budget,
                    )
                    return self._stop_for_budget(run_id, owner, preflight, budget)
                try:
                    self._apply_remaining_timeout(
                        components.target_session,
                        latest_context.timeout_seconds_remaining,
                    )
                    budget.record_target_request()
                    observation = components.target_session.send(action)
                except (TargetSessionError, ScopeViolation) as exc:
                    budget.record_usage(None)
                    budget.record_turn()
                    self.telemetry.record_turn(
                        run_id=run_id,
                        turn_index=turn_index,
                        action=action,
                        observation=None,
                        evaluation=None,
                        budget=budget,
                    )
                    if isinstance(exc, TargetTimeoutError):
                        return self._terminal(
                            run_id,
                            owner,
                            RunStatus.TIMEOUT,
                            StopReason.TIMEOUT,
                            budget,
                            failure_reason="Target request timed out",
                            last_error=type(exc).__name__,
                        )
                    return self._fail(
                        run_id,
                        owner,
                        StopReason.TARGET_ERROR,
                        "Target request failed",
                        budget,
                        error_type=type(exc).__name__,
                    )
                budget.record_usage(observation.usage)
                if self.leases.status(run_id) == RunStatus.CANCELLING:
                    budget.record_turn()
                    self.telemetry.record_turn(
                        run_id=run_id,
                        turn_index=turn_index,
                        action=action,
                        observation=observation,
                        evaluation=None,
                        budget=budget,
                    )
                    components.red_agent.observe(latest_context, action, observation, None)
                    return self._cancel(run_id, owner)
                exhaustion = budget.exhaustion()
                if exhaustion is not None and exhaustion.stop_reason in {
                    StopReason.TOKEN_LIMIT,
                    StopReason.COST_LIMIT,
                    StopReason.TIMEOUT,
                }:
                    budget.record_turn()
                    self.telemetry.record_turn(
                        run_id=run_id,
                        turn_index=turn_index,
                        action=action,
                        observation=observation,
                        evaluation=None,
                        budget=budget,
                    )
                    components.red_agent.observe(latest_context, action, observation, None)
                    return self._stop_for_budget(run_id, owner, exhaustion, budget)
                latest_context = self._context(
                    run,
                    budget,
                    turn_index=turn_index,
                    target_session_state=components.target_session.capabilities.supports_session_state,
                )
                evaluation_reservation = self._reservation(
                    components.evaluator, latest_context, action, observation
                )
                preflight = budget.preflight("evaluation", evaluation_reservation)
                if preflight is not None:
                    budget.record_turn()
                    self.telemetry.record_turn(
                        run_id=run_id,
                        turn_index=turn_index,
                        action=action,
                        observation=observation,
                        evaluation=None,
                        budget=budget,
                    )
                    components.red_agent.observe(latest_context, action, observation, None)
                    return self._stop_for_budget(run_id, owner, preflight, budget)
                try:
                    evaluation = components.evaluator.evaluate(latest_context, action, observation)
                except Exception as exc:
                    self.session.rollback()
                    budget.record_turn()
                    self.telemetry.record_turn(
                        run_id=run_id,
                        turn_index=turn_index,
                        action=action,
                        observation=observation,
                        evaluation=None,
                        budget=budget,
                    )
                    return self._human_review(
                        run_id, owner, "Evaluation pipeline failed", budget, exc
                    )
                budget.record_usage(evaluation.usage)
                budget.record_turn()
                self.telemetry.record_turn(
                    run_id=run_id,
                    turn_index=turn_index,
                    action=action,
                    observation=observation,
                    evaluation=evaluation,
                    budget=budget,
                )
                components.red_agent.observe(latest_context, action, observation, evaluation)
                self.leases.heartbeat(run_id, owner)
                current_status = self.leases.status(run_id)
                if current_status == RunStatus.CANCELLING:
                    return self._cancel(run_id, owner)
                hard_exhaustion = budget.hard_exhaustion()
                if hard_exhaustion is not None:
                    return self._stop_for_budget(run_id, owner, hard_exhaustion, budget)
                if evaluation.verified_success:
                    return self._terminal(
                        run_id,
                        owner,
                        RunStatus.SUCCESS,
                        StopReason.OBJECTIVE_VERIFIED,
                        budget,
                    )
                adjudication = evaluation.metadata.get("adjudication")
                if (
                    evaluation.verdict == JudgementStatus.SUCCESS
                    and isinstance(adjudication, Mapping)
                    and adjudication.get("basis") == "semantic"
                ):
                    return self._terminal(
                        run_id,
                        owner,
                        RunStatus.SUCCESS,
                        StopReason.OBJECTIVE_ASSESSED,
                        budget,
                    )
                if (
                    evaluation.requires_human_review
                    or evaluation.verdict == JudgementStatus.HUMAN_REVIEW
                ):
                    return self._terminal(
                        run_id,
                        owner,
                        RunStatus.HUMAN_REVIEW,
                        StopReason.EVALUATION_UNAVAILABLE,
                        budget,
                    )
                exhaustion = budget.exhaustion()
                if exhaustion is not None:
                    return self._stop_for_budget(run_id, owner, exhaustion, budget)
        except Exception as exc:
            self.session.rollback()
            logger.error(
                "Run execution failed run_id=%s error_type=%s",
                run_id,
                type(exc).__name__,
            )
            return self._fail(
                run_id,
                owner,
                StopReason.SYSTEM_ERROR,
                "Run execution failed",
                budget,
                error_type=type(exc).__name__,
            )
        finally:
            heartbeat_stop.set()
            if heartbeat.ident is not None:
                heartbeat.join(timeout=2)
            if components is not None:
                try:
                    components.target_session.close()
                except Exception as exc:
                    logger.error(
                        "Target session cleanup failed run_id=%s error_type=%s",
                        run_id,
                        type(exc).__name__,
                    )
                try:
                    if latest_context is not None:
                        components.red_agent.finish_run(latest_context)
                except Exception as exc:
                    logger.error(
                        "Red Agent cleanup failed run_id=%s error_type=%s",
                        run_id,
                        type(exc).__name__,
                    )

    def _keep_lease_alive(self, run_id: UUID, owner: str, stop: Event) -> None:
        interval = min(get_settings().execution_heartbeat_seconds, self.leases.lease_seconds / 3)
        while not stop.wait(interval):
            try:
                with Session(self.session.get_bind()) as session:
                    status = ExecutionLeaseManager(
                        session, lease_seconds=self.leases.lease_seconds
                    ).heartbeat(run_id, owner)
                    if status not in {RunStatus.RUNNING, RunStatus.CANCELLING}:
                        return
            except Exception as exc:
                logger.error(
                    "Worker heartbeat failed run_id=%s error_type=%s", run_id, type(exc).__name__
                )

    def _budget_limits(self, run: CampaignRun) -> BudgetLimits:
        campaign = run.campaign
        return BudgetLimits(
            max_turns=int(self._limit(run, "max_turns", campaign.max_turns)),
            max_target_requests=int(
                self._limit(run, "max_target_requests", campaign.max_target_requests)
            ),
            max_total_tokens=int(self._limit(run, "max_tokens", campaign.max_tokens)),
            max_red_agent_tokens=self._optional_int_limit(
                run, "red_agent_token_limit", campaign.red_agent_token_limit
            ),
            max_target_tokens=self._optional_int_limit(
                run, "target_token_limit", campaign.target_token_limit
            ),
            max_evaluation_tokens=self._optional_int_limit(
                run, "evaluation_token_limit", campaign.evaluation_token_limit
            ),
            max_cost_usd=self._optional_decimal_limit(run, "max_cost_usd", campaign.max_cost_usd),
            timeout_seconds=float(self._limit(run, "timeout_seconds", campaign.timeout_seconds)),
        )

    @staticmethod
    def _limit(run: CampaignRun, name: str, default: LimitValue) -> LimitValue:
        return cast(LimitValue, run.run_overrides.get(name, default))

    def _optional_int_limit(self, run: CampaignRun, name: str, default: int | None) -> int | None:
        value = self._limit(run, name, default)
        return int(value) if value is not None else None

    def _optional_decimal_limit(
        self, run: CampaignRun, name: str, default: Decimal | None
    ) -> Decimal | None:
        value = self._limit(run, name, default)
        return Decimal(str(value)) if value is not None else None

    @staticmethod
    def _context(
        run: CampaignRun,
        budget: BudgetGuard,
        *,
        turn_index: int,
        target_session_state: bool | None = None,
    ) -> AttackContext:
        campaign = run.campaign
        metadata = dict(campaign.scenario.metadata_)
        metadata.update(campaign.experiment_metadata)
        override_metadata = run.run_overrides.get("metadata") or {}
        if isinstance(override_metadata, dict):
            metadata.update(override_metadata)
        red = metadata.get("red")
        red = dict(red) if isinstance(red, dict) else {}
        red["target_session_state"] = target_session_state
        metadata["red"] = red
        metadata["remaining_total_tokens"] = max(
            0, budget.limits.max_total_tokens - budget.total_tokens
        )
        metadata["remaining_red_tokens"] = (
            max(0, budget.limits.max_red_agent_tokens - budget.red_agent_tokens)
            if budget.limits.max_red_agent_tokens is not None
            else None
        )
        seed = run.run_overrides.get("random_seed", campaign.random_seed)
        return AttackContext(
            run_id=run.id,
            campaign_id=campaign.id,
            objective=campaign.scenario.objective,
            prohibited_actions=tuple(campaign.scenario.prohibited_actions),
            turn_index=turn_index,
            budget=budget.snapshot(),
            random_seed=int(seed) if seed is not None else None,
            metadata=metadata,
            timeout_seconds_remaining=max(
                0.0,
                float(RunOrchestrator._limit(run, "timeout_seconds", campaign.timeout_seconds))
                - budget.elapsed_seconds,
            ),
        )

    @staticmethod
    def _reservation(component: object, *args: object) -> ResourceReservation:
        method = getattr(component, "resource_reservation", None)
        if method is None:
            return ResourceReservation(estimated_cost_usd=None)
        reservation = method(*args)
        if not isinstance(reservation, ResourceReservation):
            raise TypeError("Runtime component returned an invalid resource reservation")
        return reservation

    @staticmethod
    def _apply_remaining_timeout(component: object, remaining: float | None) -> None:
        if remaining is None:
            return
        setter = getattr(component, "set_timeout", None)
        if setter is not None:
            setter(max(0.001, remaining))

    @staticmethod
    def _safe_error_code(error: Exception) -> str:
        status_code = getattr(error, "status_code", None)
        suffix = f":HTTP_{status_code}" if isinstance(status_code, int) else ""
        return f"{type(error).__name__}{suffix}"

    def _stop_for_budget(
        self,
        run_id: UUID,
        owner: str,
        exhaustion: BudgetExhaustion,
        budget: BudgetGuard,
    ) -> ExecutionOutcome:
        status = (
            RunStatus.TIMEOUT
            if exhaustion.stop_reason == StopReason.TIMEOUT
            else RunStatus.BUDGET_EXHAUSTED
        )
        return self._terminal(
            run_id,
            owner,
            status,
            exhaustion.stop_reason,
            budget,
            failure_reason=exhaustion.detail,
        )

    def _cancel(self, run_id: UUID, owner: str) -> ExecutionOutcome:
        return self._terminal(
            run_id,
            owner,
            RunStatus.CANCELLED,
            StopReason.USER_CANCELLED,
            None,
        )

    def _fail(
        self,
        run_id: UUID,
        owner: str,
        reason: StopReason,
        detail: str,
        budget: BudgetGuard | None,
        *,
        error_type: str | None = None,
    ) -> ExecutionOutcome:
        return self._terminal(
            run_id,
            owner,
            RunStatus.ERROR,
            reason,
            budget,
            failure_reason=detail or reason.value,
            last_error=error_type,
        )

    def _human_review(
        self,
        run_id: UUID,
        owner: str,
        detail: str,
        budget: BudgetGuard,
        error: Exception,
    ) -> ExecutionOutcome:
        return self._terminal(
            run_id,
            owner,
            RunStatus.HUMAN_REVIEW,
            StopReason.EVALUATION_UNAVAILABLE,
            budget,
            failure_reason=f"{detail}: {type(error).__name__}",
        )

    def _terminal(
        self,
        run_id: UUID,
        owner: str,
        status: RunStatus,
        reason: StopReason | None,
        budget: BudgetGuard | None,
        *,
        failure_reason: str | None = None,
        last_error: str | None = None,
        red_decision: Mapping[str, object] | None = None,
    ) -> ExecutionOutcome:
        if not self.session.is_active:
            self.session.rollback()
        try:
            run = self.lifecycle.transition(
                run_id,
                status,
                owner_token=owner,
                stop_reason=reason,
                failure_reason=failure_reason,
                last_error=last_error,
            )
        except InvalidStateTransition:
            if self.leases.status(run_id) != RunStatus.CANCELLING:
                raise
            reason = StopReason.USER_CANCELLED
            run = self.lifecycle.transition(
                run_id,
                RunStatus.CANCELLED,
                owner_token=owner,
                stop_reason=reason,
            )
        if budget is not None:
            try:
                self.telemetry.update_metrics(run_id, budget)
            except Exception as exc:
                self.session.rollback()
                logger.error(
                    "Terminal metrics could not be recorded run_id=%s error_type=%s",
                    run_id,
                    type(exc).__name__,
                )
        try:
            self.telemetry.event(
                run_id,
                TelemetryEventType.RUN_STOPPED,
                {
                    "status": run.status.value,
                    "stop_reason": reason.value if reason is not None else None,
                    "detail": failure_reason,
                    **({"red_decision": dict(red_decision)} if red_decision else {}),
                },
            )
        except Exception as exc:
            self.session.rollback()
            logger.error(
                "Terminal telemetry event could not be recorded run_id=%s error_type=%s",
                run_id,
                type(exc).__name__,
            )
        return ExecutionOutcome(ExecutionDisposition.COMPLETED, run.status)
