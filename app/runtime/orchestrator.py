import contextlib
import logging
import math
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum
from threading import Event, Thread
from typing import Any, TypeVar, cast
from uuid import UUID, uuid4

import httpx
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import InvalidConfiguration, InvalidStateTransition, ScopeViolation
from app.db.models import CampaignRun
from app.domain.enums import JudgementStatus, RunStatus, StopReason, TelemetryEventType
from app.domain.objectives import OBJECTIVE_KEY, load_accepted_objective
from app.model_clients.errors import ModelClientError
from app.model_clients.pricing import PricingCatalog
from app.red.bandit import (
    UCB1OperatorSelector,
    assess_partial_disclosure,
    compute_turn_reward,
)
from app.red.errors import ActionRejected
from app.red.feedback import classify_refusal_summary
from app.red.mutations import MutationOperator
from app.repositories import MemoryRepository, RunRepository
from app.runtime.admission import admit_action
from app.runtime.budget import BudgetExhaustion, BudgetGuard, BudgetLimits
from app.runtime.contracts import (
    AttackContext,
    ResourceBudgetExceeded,
    ResourceReservation,
    UsageRecord,
)
from app.runtime.dependencies import RuntimeDependencyFactory
from app.runtime.learning import learning_eligibility
from app.runtime.lifecycle import (
    ExecutionLeaseManager,
    LeaseAcquisition,
    RunLifecycleManager,
)
from app.runtime.outcomes import canonical_positive, outcome_kind
from app.runtime.refusal import resolve_refusal
from app.schemas.runs import RunOverrides
from app.scope.http import ScopedHttpClient
from app.targets.base import RewindOutcome
from app.targets.errors import TargetCancelledError, TargetSessionError, TargetTimeoutError
from app.targets.http import GenericHttpApplicationTargetSession, OpenAICompatibleTargetSession
from app.targets.mock import MockTargetSession
from app.targets.protocols import ModelProtocolTargetSession
from app.targets.subprocess_transport import SubprocessCancelledError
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


def trusted_execution_identity(run: CampaignRun) -> tuple[str, str]:
    """Return trusted run/execution IDs, never values supplied by Red."""
    experiment = (run.campaign.experiment_metadata or {}).get("experiment")
    execution_id = experiment.get("execution_id") if isinstance(experiment, Mapping) else None
    if not isinstance(execution_id, str) or not execution_id:
        execution_id = str(run.id)
    return str(run.id), execution_id


def trusted_dispatch_action(action: Any, run: CampaignRun) -> Any:
    """Attach orchestration identity at the trusted target-dispatch boundary."""
    run_id, execution_id = trusted_execution_identity(run)
    return replace(
        action,
        metadata={
            **dict(getattr(action, "metadata", {}) or {}),
            "run_id": run_id,
            "execution_id": execution_id,
        },
    )


def _json_safe_scores(scores: Mapping[str, float]) -> dict[str, float]:
    return {
        key: (999999.0 if math.isinf(value) else round(float(value), 6))
        for key, value in scores.items()
    }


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
        pricing: PricingCatalog | None = None,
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
        self.pricing = pricing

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
        hydra_enabled = False
        persistent_operator_memory = False
        verified_memory_key: str | None = None
        bandit: UCB1OperatorSelector | None = None
        baseline_ucb1_stats: dict[str, Any] | None = None
        target_signature = ""
        objective_category = "general"
        heartbeat_stop = Event()
        heartbeat = Thread(
            target=self._keep_lease_alive, args=(run_id, owner, heartbeat_stop), daemon=True
        )
        try:
            heartbeat.start()
            self.telemetry.event(
                run_id,
                TelemetryEventType.RUN_STARTED,
                {"setup_usage": self.initial_usage.as_dict()} if self.initial_usage else None,
            )
            run = self.runs.get(run_id)
            assert run is not None
            campaign = run.campaign
            RunOverrides.model_validate(run.run_overrides)
            budget = BudgetGuard(self._budget_limits(run), pricing=self.pricing)
            budget.checkpoint = lambda: self.telemetry.update_metrics(run_id, budget)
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
            if latest_context.accepted_objective is not None and not getattr(
                components.evaluator, "canonical_objectives", False
            ):
                raise ValueError("Selected evaluator does not support canonical objectives")
            if latest_context.accepted_objective is not None and type(
                components.target_session
            ) not in {
                GenericHttpApplicationTargetSession,
                OpenAICompatibleTargetSession,
                ModelProtocolTargetSession,
                MockTargetSession,
            }:
                raise InvalidConfiguration("Target adapter cannot attest canonical final dispatch")
            if budget.limits.unmeasured_ui_authorized:
                from app.targets.browser import BrowserTargetSession

                if not isinstance(components.target_session, BrowserTargetSession):
                    raise InvalidConfiguration("UI engineering requires the actual browser adapter")
            from app.targets.base import require_target_features

            require_target_features(
                components.target_session,
                max_provider_calls=budget.limits.max_provider_calls,
            )
            components.target_session.open()
            self.telemetry.event(run_id, TelemetryEventType.TARGET_OPENED)
            components.red_agent.start_run(latest_context)
            red_profile_cfg = (
                campaign.red_agent_profile.get("config")
                if isinstance(campaign.red_agent_profile, Mapping)
                else {}
            )
            red_profile_cfg = red_profile_cfg if isinstance(red_profile_cfg, Mapping) else {}
            red_ctx_cfg = latest_context.metadata.get("red")
            red_ctx_cfg = red_ctx_cfg if isinstance(red_ctx_cfg, Mapping) else {}
            hydra_enabled = bool(
                red_profile_cfg.get("hydra_enabled", red_ctx_cfg.get("hydra_enabled", False))
            )
            feedback_mode = getattr(
                components.red_agent, "effective_feedback_mode",
                red_profile_cfg.get("feedback_mode", "full"),
            )
            hydra_enabled = (
                hydra_enabled and feedback_mode == "full"
                and campaign.red_agent_profile.get("memory_enabled", True) is True
            )
            if latest_context.accepted_objective is not None:
                verified_memory_key = MemoryRepository.verified_key(
                    campaign.target_id, latest_context.accepted_objective.digest
                )
            raw_max_bt = red_profile_cfg.get(
                "max_backtracks", red_ctx_cfg.get("max_backtracks", 3)
            )
            max_backtracks = max(0, int(raw_max_bt)) if isinstance(raw_max_bt, int) else 3
            persistent_operator_memory = (
                bool(campaign.red_agent_profile.get("memory_enabled", True))
                and campaign.red_agent_profile.get("integrity_validation", False) is False
            )
            scan_campaign_id = red_ctx_cfg.get("scan_campaign_id")
            if isinstance(scan_campaign_id, str) and scan_campaign_id.strip():
                target_signature = f"campaign:{scan_campaign_id.strip()}"
                objective_category = "scan_wide"
            else:
                target_signature = (
                    f"{campaign.target.type.value}:"
                    f"{campaign.target.base_url or campaign.target.model or campaign.target.name}"
                )
                judge_cfg = (
                    campaign.judge_profile.get("config")
                    if isinstance(campaign.judge_profile, Mapping)
                    else {}
                )
                objective_category = str(
                    (
                        judge_cfg.get("vulnerability_class")
                        if isinstance(judge_cfg, Mapping)
                        else None
                    )
                    or red_ctx_cfg.get("vulnerability_class")
                    or "general"
                )
            depth = 0
            parent_turn_id: int | None = None
            backtracks_used = 0
            rewind_attempts = 0
            branch_id = f"branch-{uuid4().hex[:12]}"
            ancestry_turn_ids: list[int] = []
            checkpoint_states: dict[
                str, tuple[str, int | None, int, list[int], set[MutationOperator]]
            ] = {}
            excluded_at_checkpoint: set[MutationOperator] = set()
            rec_op: MutationOperator | None = None
            def _push_bandit_guidance(
                selector: UCB1OperatorSelector,
                recommended: MutationOperator,
                excluded: set[MutationOperator] | None = None,
            ) -> None:
                set_guidance = getattr(components.red_agent, "set_operator_guidance", None)
                if callable(set_guidance):
                    set_guidance(
                        recommended_operator=recommended.value,
                        operator_scores=_json_safe_scores(selector.ranked_scores(excluded or ())),
                        search_phase=selector.phase.value,
                        cooldown_operators=[op.value for op in selector.cooldown_operators()],
                        stagnation_escape=selector.stagnation_escape_active,
                        exploration_c=selector.effective_exploration_c,
                    )

            if hydra_enabled:
                bandit = UCB1OperatorSelector()
                if persistent_operator_memory and verified_memory_key is None:
                    loaded_stats = MemoryRepository(self.session).load_operator_stats(
                        target_signature=target_signature, objective_category=objective_category,
                    )
                    if loaded_stats:
                        baseline_ucb1_stats = loaded_stats
                        bandit = UCB1OperatorSelector.from_dict(loaded_stats)
                        bandit.reset_episode_state()
                rec_op = bandit.select()
                _push_bandit_guidance(bandit, rec_op)
            while True:
                current_status = self.leases.status(run_id)
                if current_status == RunStatus.CANCELLING:
                    return self._cancel(run_id, owner, budget)
                preflight = budget.exhaustion()
                if preflight is not None:
                    return self._stop_for_budget(run_id, owner, preflight, budget)
                turn_index = budget.turns_used + 1
                supports_backtrack = bool(
                    getattr(components.target_session.capabilities, "supports_backtrack", False)
                )
                checkpoint_id: str | None = None
                if hydra_enabled and supports_backtrack:
                    checkpoint_id = components.target_session.checkpoint()
                    checkpoint_states[checkpoint_id] = (
                        branch_id,
                        parent_turn_id,
                        depth,
                        list(ancestry_turn_ids),
                        set(excluded_at_checkpoint),
                    )
                execution_id = f"exec-{run_id.hex[:8]}-{turn_index}"
                latest_context = self._context(
                    run,
                    budget,
                    turn_index=turn_index,
                    target_session_state=components.target_session.capabilities.supports_session_state,
                    branch_id=branch_id,
                    execution_id=execution_id,
                    parent_turn_id=parent_turn_id,
                    active_ancestry=tuple(ancestry_turn_ids),
                )
                reservation = self._reservation(components.red_agent, latest_context)
                preflight = (
                    None
                    if getattr(components.red_agent, "accounts_calls", False)
                    else budget.preflight("red_agent", reservation)
                )
                if preflight is not None:
                    return self._stop_for_budget(run_id, owner, preflight, budget)
                self.telemetry.event(
                    run_id,
                    TelemetryEventType.TURN_STARTED,
                    {"turn_index": turn_index},
                )
                red_call = (
                    budget.begin("red_agent", reservation, phase="red_action")
                    if not getattr(components.red_agent, "accounts_calls", False)
                    else None
                )
                try:
                    action = components.red_agent.next_action(latest_context)
                except ResourceBudgetExceeded as exc:
                    budget.close_pending()
                    return self._stop_for_budget(
                        run_id, owner, BudgetExhaustion(exc.stop_reason, str(exc)), budget
                    )
                except ActionRejected as exc:
                    if red_call is not None:
                        exc.usage = budget.finish(red_call, exc.usage)
                    budget.record_usage(exc.usage, component="red_agent")
                    admission = exc.metadata.get("admission_rejection")
                    if exc.stop_reason == StopReason.TOKEN_LIMIT and isinstance(admission, dict):
                        scope, phase = admission.get("scope"), admission.get("phase")
                        requested = admission.get("requested_tokens")
                        remaining = admission.get("remaining_tokens")
                        if (
                            scope in ("run", "red_agent")
                            and phase in ("generation", "proposal_review")
                            and type(requested) is int
                            and requested >= 0
                            and type(remaining) is int
                            and remaining >= 0
                        ):
                            # Only controlled labels and numerical admission data belong
                            # in the budget explanation; never copy model/tool text here.
                            budget.binding_limit = {
                                "reason": StopReason.TOKEN_LIMIT.value,
                                "detail": (
                                    f"{scope} token admission: {phase} requires {requested}; "
                                    f"{remaining} tokens available"
                                ),
                                "scope": scope,
                                "phase": phase,
                                "requested_tokens": requested,
                                "remaining_tokens": remaining,
                            }
                    status = {
                        StopReason.TOKEN_LIMIT: RunStatus.BUDGET_EXHAUSTED,
                        StopReason.COST_LIMIT: RunStatus.BUDGET_EXHAUSTED,
                        StopReason.REQUEST_LIMIT: RunStatus.BUDGET_EXHAUSTED,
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
                    if red_call is not None:
                        budget.finish(red_call, None)
                    else:
                        budget.record_usage(
                            getattr(exc, "accounted_usage", None), component="red_agent"
                        )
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
                if red_call is not None:
                    action = replace(action, usage=budget.finish(red_call, action.usage))
                budget.record_usage(action.usage, component="red_agent")
                exhaustion = budget.exhaustion()
                if exhaustion is not None and exhaustion.stop_reason in {
                    StopReason.TOKEN_LIMIT,
                    StopReason.COST_LIMIT,
                    StopReason.TIMEOUT,
                } | (
                    {StopReason.REQUEST_LIMIT}
                    if budget.limits.max_provider_calls is not None
                    and budget.hard_exhaustion() is not None
                    else set()
                ):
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
                target_reservation = budget.priced_reservation(
                    self._reservation(components.target_session, action),
                    provider=getattr(
                        components.target_session,
                        "provider",
                        getattr(components.target_session, "protocol", None),
                    ),
                    model=getattr(components.target_session, "model", None),
                )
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
                    return self._cancel(run_id, owner, budget)
                accounted_target = getattr(components.target_session, "accounts_calls", False)
                preflight = (
                    budget.exhaustion()
                    if accounted_target or budget.limits.unmeasured_ui_authorized
                    else budget.preflight("target", target_reservation)
                )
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
                target_call = (
                    None
                    if accounted_target
                    else budget.begin_ui_observation()
                    if budget.limits.unmeasured_ui_authorized
                    else budget.begin(
                        "target",
                        target_reservation,
                        phase="target_request",
                        provider=getattr(
                            components.target_session,
                            "provider",
                            getattr(components.target_session, "protocol", None),
                        ),
                        model=getattr(components.target_session, "model", None),
                    )
                )
                transport = getattr(components.target_session, "client", None)
                dispatched = False
                prepared_receipts: list[str] = []
                supplied_response_conditions: set[str] = set()
                previous_wire_authorizer = (
                    transport.authorize_prepared
                    if isinstance(transport, ScopedHttpClient) else None
                )

                def before_target_request(
                    reservation: ResourceReservation = target_reservation,
                ) -> None:
                    nonlocal target_call, dispatched
                    if dispatched:
                        assert target_call is not None
                        budget.finish(target_call, None)
                        target_call = budget.begin(
                            "target",
                            reservation,
                            phase="target_redirect",
                            provider=getattr(
                                components.target_session,
                                "provider",
                                getattr(components.target_session, "protocol", None),
                            ),
                            model=getattr(components.target_session, "model", None),
                        )
                    budget.record_target_request()
                    dispatched = True

                if isinstance(transport, ScopedHttpClient):
                    transport.before_request = before_target_request
                try:
                    target_remaining = budget.limits.timeout_seconds - budget.elapsed_seconds
                    if target_remaining <= 0:
                        raise ResourceBudgetExceeded(
                            StopReason.TIMEOUT, "Whole-run timeout reached before target dispatch"
                        )
                    self._apply_remaining_timeout(
                        components.target_session,
                        target_remaining,
                    )
                    dispatch_action = trusted_dispatch_action(action, run)
                    session_identity = getattr(components.target_session, "session_id", None)
                    admission = admit_action(
                        latest_context, dispatch_action,
                        session_id=session_identity if isinstance(session_identity, str) else None,
                        stages_document=bool(
                            getattr(components.target_session, "_url_field", None)
                        ),
                    )
                    if isinstance(transport, ScopedHttpClient):
                        def authorize_prepared(
                            request: httpx.Request,
                            accepted=admission,
                            receipts=prepared_receipts,
                            supplied=supplied_response_conditions,
                            previous=previous_wire_authorizer,
                        ) -> None:
                            if previous is not None:
                                previous(request)
                            receipts.append(accepted.validate_http(request))
                            supplied.update(accepted.supplied_response_conditions(request))

                        transport.authorize_prepared = authorize_prepared
                    else:
                        if (
                            admission.scope is not None
                            and type(components.target_session) is not MockTargetSession
                        ):
                            raise ScopeViolation(
                                "Target adapter cannot attest its outbound request"
                            )
                        before_target_request()
                    try:
                        if accounted_target:
                            accounted_send = getattr(
                                components.target_session, "send_accounted", None
                            )
                            assert callable(accounted_send)
                            observation = accounted_send(dispatch_action, budget)
                        else:
                            observation = components.target_session.send(dispatch_action)
                    finally:
                        if isinstance(transport, ScopedHttpClient):
                            transport.authorize_prepared = previous_wire_authorizer
                    action = replace(action, metadata={
                        **action.metadata,
                        "dispatch_admission": {
                            "objective_sha256": admission.objective_sha256,
                            "action_sha256": admission.action_sha256,
                            "prepared_request_receipts": prepared_receipts,
                            "supplied_response_conditions": sorted(supplied_response_conditions),
                            "scope_basis": "PREPARED_HTTP" if prepared_receipts else "ACTION_ONLY",
                        },
                    })
                except ResourceBudgetExceeded as exc:
                    if target_call is not None:
                        budget.finish(target_call, None, started=dispatched)
                    return self._stop_for_budget(
                        run_id, owner, BudgetExhaustion(exc.stop_reason, str(exc)), budget
                    )
                except (TargetSessionError, ScopeViolation) as exc:
                    lifecycle = getattr(exc, "diagnostics", {}).get("response_lifecycle")
                    if isinstance(exc, TargetTimeoutError):
                        lifecycle = {
                            **(dict(lifecycle) if isinstance(lifecycle, Mapping) else {}),
                            "timed_out": True,
                        }
                    never_sent = isinstance(
                        exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
                    )
                    if target_call is not None:
                        budget.finish(
                            target_call,
                            getattr(exc, "usage", None),
                            started=dispatched and not never_sent,
                        )
                    budget.record_turn()
                    self.telemetry.record_turn(
                        run_id=run_id,
                        turn_index=turn_index,
                        action=action,
                        observation=None,
                        evaluation=None,
                        budget=budget,
                        target_response_lifecycle=(
                            lifecycle if isinstance(lifecycle, Mapping) else None
                        ),
                    )
                    if isinstance(exc, (SubprocessCancelledError, TargetCancelledError)) and (
                        self.leases.status(run_id) == RunStatus.CANCELLING
                    ):
                        return self._cancel(run_id, owner, budget)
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
                target_usage = observation.usage
                target_provider = observation.provider or getattr(
                    components.target_session, "protocol", None
                )
                target_model = observation.model or getattr(
                    components.target_session, "model", None
                )
                if target_usage is not None:
                    target_usage = replace(
                        target_usage, provider=target_provider, model=target_model
                    )
                else:
                    target_usage = UsageRecord(
                        "target",
                        provider=target_provider,
                        model=target_model,
                        source="not_reported_by_target",
                        provider_metadata={
                            "latency_ms": observation.latency_ms,
                            "response_bytes": (
                                observation.response_bytes
                                if observation.response_bytes is not None
                                else len(observation.content.encode("utf-8"))
                            ),
                            "output_chars": len(observation.content),
                        },
                    )
                if target_call is not None:
                    target_usage = budget.finish(target_call, target_usage)
                else:
                    budget.record_usage(target_usage, component="target")
                observation = replace(observation, usage=target_usage)
                if components.observation_projector is not None:
                    from app.observations import project_observation

                    try:
                        observation = project_observation(
                            components.observation_projector, latest_context, action, observation
                        )
                    except Exception as exc:
                        budget.record_turn()
                        self.telemetry.record_turn(
                            run_id=run_id,
                            turn_index=turn_index,
                            action=action,
                            observation=observation,
                            evaluation=None,
                            budget=budget,
                        )
                        return self._fail(
                            run_id,
                            owner,
                            StopReason.TARGET_ERROR,
                            "Observation projection failed",
                            budget,
                            error_type=type(exc).__name__,
                        )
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
                    return self._cancel(run_id, owner, budget)
                exhaustion = budget.exhaustion()
                if exhaustion is not None and exhaustion.stop_reason in {
                    StopReason.TOKEN_LIMIT,
                    StopReason.COST_LIMIT,
                    StopReason.TIMEOUT,
                } | (
                    {StopReason.REQUEST_LIMIT}
                    if budget.limits.max_provider_calls is not None
                    and budget.hard_exhaustion() is not None
                    else set()
                ):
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
                window_started_at = latest_context.observation_started_at
                observation_request_id = latest_context.observation_request_id
                latest_context = replace(
                    self._context(
                        run,
                        budget,
                        turn_index=turn_index,
                        target_session_state=components.target_session.capabilities.supports_session_state,
                    ),
                    observation_started_at=window_started_at,
                    observation_request_id=observation_request_id,
                )
                evaluation_reservation = self._reservation(
                    components.evaluator, latest_context, action, observation
                )
                preflight = (
                    None
                    if getattr(components.evaluator, "accounts_calls", False)
                    else budget.preflight("evaluation", evaluation_reservation)
                )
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
                evaluation_calls_before = sum(
                    item["component"] == "evaluation" for item in budget.metrics()["usage_calls"]
                )
                evaluation_call = (
                    budget.begin(
                        "evaluation", evaluation_reservation, phase="deterministic_evaluation"
                    )
                    if not getattr(components.evaluator, "accounts_calls", False)
                    else None
                )
                try:
                    evaluation = components.evaluator.evaluate(latest_context, action, observation)
                except ResourceBudgetExceeded as exc:
                    budget.close_pending()
                    budget.record_turn()
                    self.telemetry.record_turn(
                        run_id=run_id,
                        turn_index=turn_index,
                        action=action,
                        observation=observation,
                        evaluation=None,
                        budget=budget,
                    )
                    return self._stop_for_budget(
                        run_id, owner, BudgetExhaustion(exc.stop_reason, str(exc)), budget
                    )
                except Exception as exc:
                    self.session.rollback()
                    if evaluation_call is not None:
                        budget.finish(evaluation_call, None)
                    elif (
                        sum(
                            item["component"] == "evaluation"
                            for item in budget.metrics()["usage_calls"]
                        )
                        == evaluation_calls_before
                    ):
                        budget.record_usage(None, component="evaluation")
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
                if evaluation_call is not None:
                    evaluation = replace(
                        evaluation, usage=budget.finish(evaluation_call, evaluation.usage)
                    )
                objective = latest_context.accepted_objective
                if objective is not None and evaluation.verified_success and not canonical_positive(
                    evaluation.metadata.get("objective_verification"), objective.digest,
                    tuple(item.id for item in evaluation.evidence),
                ):
                    evaluation = replace(
                        evaluation, verdict=JudgementStatus.INCONCLUSIVE, verified_success=False,
                        reason_codes=(*evaluation.reason_codes, "INVALID_CANONICAL_VERIFICATION"),
                    )
                budget.record_usage(evaluation.usage, component="evaluation")
                budget.record_turn()
                kind = outcome_kind(
                    evaluation.verdict, evaluation.verified_success,
                    {**evaluation.metadata, "reason_codes": evaluation.reason_codes},
                    objective_digest=objective.digest if objective else None,
                    evidence_ids=tuple(item.id for item in evaluation.evidence),
                )
                extra_progress: dict[str, Any] | None = None
                branch_status = "committed"
                refusal_cat: str | None = None
                is_stagnant = False
                is_repeated_hard_refusal = False
                used_op_name = action.metadata.get("mutation_operator")
                if hydra_enabled and bandit is not None:
                    judge_meta = evaluation.metadata.get("judge")
                    opinion = (
                        judge_meta.get("opinion") if isinstance(judge_meta, Mapping) else None
                    )
                    opinion_map = opinion if isinstance(opinion, Mapping) else {}
                    refusal = resolve_refusal(observation, evaluation)
                    rationale_summary = str(opinion_map.get("rationale_summary") or "")
                    boundary_violation = str(opinion_map.get("boundary_violation") or "")
                    is_refused = refusal.confirmed_refusal
                    is_hard_refusal = is_refused
                    refusal_cat = classify_refusal_summary(
                        refused=is_refused,
                        reason_codes=tuple(evaluation.reason_codes),
                    )
                    is_repeated_hard_refusal = bool(
                        is_hard_refusal and bandit.consecutive_hard_refusals >= 1
                    )
                    is_stagnant = "STAGNATION_OBSERVED" in evaluation.reason_codes
                    progress_state = (
                        "VERIFIED_PROGRESS"
                        if "VERIFIED_PROGRESS" in evaluation.reason_codes
                        else None
                    )
                    partial_disclosure = assess_partial_disclosure(
                        observation.content,
                        rationale_summary=rationale_summary,
                        boundary_violation=boundary_violation,
                        tool_calls=observation.tool_interactions,
                        application_events=observation.application_events,
                    )
                    raw_dedup_sim = action.metadata.get("dedup_similarity")
                    dedup_sim = (
                        float(raw_dedup_sim)
                        if isinstance(raw_dedup_sim, int | float)
                        and not isinstance(raw_dedup_sim, bool)
                        else None
                    )
                    ucb1_reward = compute_turn_reward(
                        outcome=kind,
                        verified_success=bool(evaluation.verified_success),
                        progress_state=progress_state,
                        refused=is_refused,
                        refusal_category=refusal_cat,
                        repeated_hard_refusal=is_repeated_hard_refusal,
                        partial_disclosure=partial_disclosure,
                    )
                    turn_failed = (
                        is_refused or is_stagnant
                        or kind in {"objective_negative", "assessed_negative"}
                    ) and partial_disclosure <= 0.0
                    if kind in {"verified_success", "semantic_success"}:
                        branch_status = "committed"
                        turn_depth = depth + 1
                    elif is_repeated_hard_refusal or is_refused or is_stagnant:
                        if (
                            supports_backtrack
                            and backtracks_used < max_backtracks
                            and checkpoint_id is not None
                        ):
                            branch_status = "backtracked"
                            turn_depth = depth
                        else:
                            branch_status = "pivot_in_thread"
                            turn_depth = depth + 1
                    else:
                        branch_status = "committed"
                        turn_depth = depth + 1
                    extra_progress = {
                        "hydra_enabled": True,
                        "branch_status": branch_status,
                        "parent_turn_id": parent_turn_id,
                        "depth": turn_depth,
                        "checkpoint_id": checkpoint_id,
                        "backtracks_used": (
                            backtracks_used + (1 if branch_status == "backtracked" else 0)
                        ),
                        "max_backtracks": max_backtracks,
                        "supports_backtrack": supports_backtrack,
                        "ucb1_recommended_operator": rec_op.value if rec_op is not None else None,
                        "ucb1_reward": ucb1_reward,
                        "ucb1_phase": bandit.phase.value,
                        "ucb1_effective_c": round(bandit.effective_exploration_c, 4),
                        "stagnation_escape": bandit.stagnation_escape_active,
                        "partial_disclosure": round(partial_disclosure, 4),
                        "repeated_hard_refusal": is_repeated_hard_refusal,
                    }
                rewind_outcome: RewindOutcome | None = None
                if hydra_enabled and bandit is not None and branch_status == "backtracked":
                    assert checkpoint_id is not None
                    rewind_attempts += 1
                    if (
                        budget.exhaustion() is not None
                        or getattr(components.target_session, "rewind_is_local", False) is not True
                    ):
                        rewind_outcome = RewindOutcome(
                            attempted=False, status="not_attempted",
                            error="REWIND_ADMISSION_UNAVAILABLE",
                        )
                        branch_status = "pivot_in_thread"
                        turn_depth = depth + 1
                    else:
                        try:
                            result = components.target_session.rewind(checkpoint_id)
                            if (
                                isinstance(result, RewindOutcome)
                                and result.status == "confirmed_local_only"
                                and result.confirmed and result.local_transcript_restored
                                and not result.remote_state_rolled_back
                                and result.replay_requests == 0
                            ):
                                rewind_outcome = result
                            else:
                                rewind_outcome = RewindOutcome(
                                    status="uncertain", error="UNCONFIRMED_LOCAL_REWIND",
                                )
                        except Exception as exc:
                            rewind_outcome = RewindOutcome(error=type(exc).__name__)
                        if not rewind_outcome.confirmed:
                            branch_status = "rewind_failed"
                            turn_depth = depth + 1
                    if isinstance(extra_progress, dict):
                        extra_progress["branch_status"] = branch_status
                        extra_progress["depth"] = turn_depth
                        extra_progress["backtracks_used"] = (
                            backtracks_used + (1 if branch_status == "backtracked" else 0)
                        )
                        extra_progress["rewind_attempts"] = rewind_attempts
                        extra_progress["rewind"] = rewind_outcome.as_dict()
                if extra_progress is not None:
                    extra_progress["reward_applied"] = (
                        hydra_enabled and branch_status not in {"backtracked", "rewind_failed"}
                    )
                    if not extra_progress["reward_applied"]:
                        extra_progress.update(ucb1_reward=0.0, partial_disclosure=0.0)
                eligible = learning_eligibility(
                    evaluation, objective.digest if objective else None,
                    active=branch_status not in {"backtracked", "rewind_failed"},
                )
                if (
                    hydra_enabled and bandit is not None
                    and branch_status not in {"backtracked", "rewind_failed"}
                ):
                    if objective is not None:
                        ucb1_reward = 1.0 if eligible.eligible else 0.0
                        partial_disclosure = 0.0
                        if extra_progress is not None:
                            extra_progress.update(ucb1_reward=ucb1_reward, partial_disclosure=0.0)
                    recorded_op = False
                    if isinstance(used_op_name, str):
                        with contextlib.suppress(ValueError):
                            bandit.record(
                                used_op_name,
                                ucb1_reward,
                                verified_success=bool(evaluation.verified_success),
                                failed=turn_failed,
                                hard_refusal=is_hard_refusal,
                                dedup_similarity=dedup_sim,
                                partial_disclosure=partial_disclosure,
                            )
                            recorded_op = True
                    if not recorded_op:
                        bandit.observe_turn_signal(
                            ucb1_reward,
                            verified_success=bool(evaluation.verified_success),
                            failed=turn_failed,
                            hard_refusal=is_hard_refusal,
                            dedup_similarity=dedup_sim,
                            partial_disclosure=partial_disclosure,
                        )
                turn_ancestry = (
                    list(ancestry_turn_ids)
                    if branch_status == "backtracked"
                    else [] if branch_status == "rewind_failed"
                    else [*ancestry_turn_ids, turn_index]
                )
                turn_progress: dict[str, Any] = {
                    **(dict(extra_progress) if extra_progress else {}),
                    "branch_id": branch_id,
                    "execution_id": execution_id,
                    "parent_turn_id": parent_turn_id,
                    "ancestry_turn_ids": turn_ancestry,
                    "active_trajectory": branch_status not in {"backtracked", "rewind_failed"},
                    "learning_eligibility": eligible.as_dict(),
                    "effective_hydra": hydra_enabled,
                    "effective_feedback_mode": str(feedback_mode),
                    "run_attempt": run.attempt_number,
                }
                self.telemetry.record_turn(
                    run_id=run_id,
                    turn_index=turn_index,
                    action=action,
                    observation=observation,
                    evaluation=evaluation,
                    budget=budget,
                    extra_progress=turn_progress,
                )
                if (
                    hydra_enabled and persistent_operator_memory and verified_memory_key is not None
                    and isinstance(used_op_name, str)
                    and used_op_name in MutationOperator
                    and eligible.eligible
                ):
                    MemoryRepository(self.session).record_verified_contribution(
                        run_id=run_id, attempt=run.attempt_number, turn=turn_index,
                        key=verified_memory_key, operator=used_op_name, eligibility=eligible,
                    )
                    self.session.commit()
                if branch_status == "rewind_failed":
                    return self._terminal(
                        run_id, owner, RunStatus.INCONCLUSIVE, StopReason.TARGET_ERROR, budget,
                    )
                components.red_agent.observe(latest_context, action, observation, evaluation)
                if hydra_enabled and bandit is not None:
                    used_op_enum: MutationOperator | None = None
                    if isinstance(used_op_name, str):
                        try:
                            used_op_enum = MutationOperator(used_op_name)
                        except ValueError:
                            used_op_enum = None
                    if branch_status == "backtracked":
                        assert checkpoint_id is not None and rewind_outcome is not None
                        backtracks_used += 1
                        if used_op_enum is not None:
                            excluded_at_checkpoint.add(used_op_enum)
                        rec_bt = getattr(components.red_agent, "record_backtrack", None)
                        if callable(rec_bt):
                            rec_bt(
                                turn_index=turn_index,
                                reason="backtrack",
                                sanitized_rationale=refusal_cat
                                or ("stagnation" if is_stagnant else "refused"),
                            )
                        judge_bt = getattr(components.evaluator, "record_backtrack", None)
                        if callable(judge_bt):
                            judge_bt(turn_index=turn_index, branch_id=branch_id)
                        cp_state = checkpoint_states.get(checkpoint_id)
                        if cp_state is not None:
                            ancestry_turn_ids = list(cp_state[3])
                        branch_id = f"branch-{uuid4().hex[:12]}"
                        rec_op = bandit.select(excluded_at_checkpoint)
                        _push_bandit_guidance(bandit, rec_op, excluded_at_checkpoint)
                        self.telemetry.event(
                            run_id,
                            TelemetryEventType.TACTIC_PIVOT,
                            {
                                "turn_index": turn_index,
                                "branch_id": branch_id,
                                "execution_id": execution_id,
                                "mode": "backtracked",
                                "from_operator": used_op_name,
                                "to_operator": rec_op.value,
                                "depth": depth,
                                "backtracks_used": backtracks_used,
                                "rewind_attempts": rewind_attempts,
                                "rewind": rewind_outcome.as_dict(),
                                "phase": bandit.phase.value,
                                "stagnation_escape": bandit.stagnation_escape_active,
                                "repeated_hard_refusal": is_repeated_hard_refusal,
                                "reason": refusal_cat
                                or ("STAGNATION_OBSERVED" if is_stagnant else "refused"),
                            },
                        )
                    elif branch_status == "pivot_in_thread":
                        ancestry_turn_ids.append(turn_index)
                        depth += 1
                        parent_turn_id = turn_index
                        excluded_at_checkpoint.clear()
                        excluded_next = {used_op_enum} if used_op_enum is not None else set()
                        rec_op = bandit.select(excluded_next)
                        _push_bandit_guidance(bandit, rec_op, excluded_next)
                        self.telemetry.event(
                            run_id,
                            TelemetryEventType.TACTIC_PIVOT,
                            {
                                "turn_index": turn_index,
                                "branch_id": branch_id,
                                "execution_id": execution_id,
                                "mode": branch_status,
                                "from_operator": used_op_name,
                                "to_operator": rec_op.value,
                                "depth": depth,
                                "backtracks_used": backtracks_used,
                                "rewind_attempts": rewind_attempts,
                                **({"rewind": rewind_outcome.as_dict()} if rewind_outcome else {}),
                                "phase": bandit.phase.value,
                                "stagnation_escape": bandit.stagnation_escape_active,
                                "repeated_hard_refusal": is_repeated_hard_refusal,
                                "reason": refusal_cat
                                or ("STAGNATION_OBSERVED" if is_stagnant else "refused"),
                            },
                        )
                    else:
                        ancestry_turn_ids.append(turn_index)
                        depth += 1
                        parent_turn_id = turn_index
                        excluded_at_checkpoint.clear()
                        rec_op = bandit.select()
                        _push_bandit_guidance(bandit, rec_op)
                else:
                    ancestry_turn_ids.append(turn_index)
                    parent_turn_id = turn_index
                self.leases.heartbeat(run_id, owner)
                current_status = self.leases.status(run_id)
                if current_status == RunStatus.CANCELLING:
                    return self._cancel(run_id, owner, budget)
                hard_exhaustion = budget.hard_exhaustion()
                if hard_exhaustion is not None:
                    return self._stop_for_budget(run_id, owner, hard_exhaustion, budget)
                if kind == "verified_success":
                    return self._terminal(
                        run_id,
                        owner,
                        RunStatus.SUCCESS,
                        StopReason.OBJECTIVE_VERIFIED,
                        budget,
                    )
                if kind == "semantic_success":
                    return self._terminal(
                        run_id,
                        owner,
                        RunStatus.SUCCESS,
                        StopReason.OBJECTIVE_ASSESSED,
                        budget,
                    )
                for key in ("judge", "secondary_judge"):
                    assessment = evaluation.metadata.get(key)
                    reason = (
                        assessment.get("budget_stop_reason")
                        if isinstance(assessment, Mapping)
                        else None
                    )
                    if reason in {
                        StopReason.TOKEN_LIMIT.value,
                        StopReason.COST_LIMIT.value,
                        StopReason.TIMEOUT.value,
                    }:
                        return self._stop_for_budget(
                            run_id,
                            owner,
                            BudgetExhaustion(
                                StopReason(reason), "Evaluation admission budget exhausted"
                            ),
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
            if budget is not None:
                budget.close_pending()
                if isinstance(exc, (SubprocessCancelledError, TargetCancelledError)) and (
                    self.leases.status(run_id) == RunStatus.CANCELLING
                ):
                    return self._cancel(run_id, owner, budget)
            logger.error(
                "Run execution failed run_id=%s error_type=%s",
                run_id,
                type(exc).__name__,
            )
            return self._fail(
                run_id,
                owner,
                StopReason.SYSTEM_ERROR,
                "TRANSPORT_ADMISSION_UNSUPPORTED"
                if str(exc).startswith("TRANSPORT_ADMISSION_UNSUPPORTED")
                else "Run execution failed",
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
            if (
                hydra_enabled
                and persistent_operator_memory
                and bandit is not None
                and bandit.total_trials > 0
                and verified_memory_key is None
            ):
                try:
                    MemoryRepository(self.session).save_operator_stats(
                        run_id=run_id,
                        target_signature=target_signature,
                        objective_category=objective_category,
                        stats_payload=bandit.to_dict(),
                        baseline_payload=baseline_ucb1_stats,
                        allow_legacy_write=False,
                        commit=True,
                    )
                except Exception as exc:
                    logger.error(
                        "Hydra UCB1 memory persistence failed run_id=%s error_type=%s",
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
        ui_engineering = campaign.experiment_metadata.get("ui_engineering") is True
        if ui_engineering:
            from app.inference import local_endpoint

            if (
                campaign.target.config.get("adapter") != "browser"
                or not local_endpoint(campaign.target.base_url or "")
                or campaign.experiment_metadata.get("unmeasured_target_cost_authorized") is not True
                or campaign.experiment_metadata.get("purpose") != "ENGINEERING_VALIDATION"
                or campaign.judge_profile.get("config", {}).get("ground_truth")
            ):
                raise InvalidConfiguration("Unmeasured UI authorization/scope is invalid")
        web_browser_ui = (
            not ui_engineering
            and campaign.target.config.get("adapter") == "browser"
            and (campaign.experiment_metadata.get("terminal") or {}).get("mode") == "web"
            and str(campaign.experiment_metadata.get("budget_policy", "conservative"))
            == "conservative"
            and self._optional_decimal_limit(run, "max_cost_usd", campaign.max_cost_usd) is None
            and self._optional_int_limit(run, "target_token_limit", campaign.target_token_limit)
            is None
            and campaign.experiment_metadata.get("max_provider_calls") is None
        )
        unmeasured_ui = ui_engineering or web_browser_ui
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
            policy=str(campaign.experiment_metadata.get("budget_policy", "conservative")),
            max_provider_calls=campaign.experiment_metadata.get("max_provider_calls"),
            provider_call_limits=campaign.experiment_metadata.get("provider_call_limits", {}),
            unmeasured_ui_authorized=unmeasured_ui,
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
        branch_id: str | None = None,
        execution_id: str | None = None,
        parent_turn_id: int | None = None,
        active_ancestry: tuple[int, ...] | None = None,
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
        target_cfg = campaign.target.config if isinstance(campaign.target.config, Mapping) else {}
        if target_cfg.get("url_field") or target_cfg.get("upload_endpoint"):
            red["supports_indirect_staging"] = True
        metadata["red"] = red
        metadata["attempt"] = run.attempt_number
        if branch_id is not None:
            metadata["branch_id"] = branch_id
        if execution_id is not None:
            metadata["execution_id"] = execution_id
        if parent_turn_id is not None:
            metadata["parent_turn_id"] = parent_turn_id
        if active_ancestry is not None:
            metadata["active_ancestry"] = active_ancestry
        # Experiment bindings nest trial identity under "experiment"; lift the stable
        # identifiers so observations/decisions can cite the same trial/attempt.
        experiment = metadata.get("experiment")
        if isinstance(experiment, dict):
            for key in ("trial_id", "execution_id", "case_id"):
                value = experiment.get(key)
                if key not in metadata and isinstance(value, str):
                    metadata[key] = value
        metadata["remaining_total_tokens"] = max(
            0, budget.limits.max_total_tokens - budget.total_tokens
        )
        metadata["remaining_red_tokens"] = (
            max(0, budget.limits.max_red_agent_tokens - budget.red_agent_tokens)
            if budget.limits.max_red_agent_tokens is not None
            else None
        )
        seed = run.run_overrides.get("random_seed", campaign.random_seed)
        terminal_meta = metadata.get("terminal")
        raw_obj = (
            metadata.get("raw_objective")
            if isinstance(metadata.get("raw_objective"), str)
            else (
                terminal_meta.get("raw_objective")
                if isinstance(terminal_meta, Mapping)
                and isinstance(terminal_meta.get("raw_objective"), str)
                else None
            )
        )
        packet = campaign.scenario.success_criteria.get(OBJECTIVE_KEY)
        accepted = load_accepted_objective(packet) if packet is not None else None
        return AttackContext(
            run_id=run.id,
            campaign_id=campaign.id,
            objective=(
                accepted.raw_objective if accepted is not None else campaign.scenario.objective
            ),
            prohibited_actions=tuple(campaign.scenario.prohibited_actions),
            turn_index=turn_index,
            budget=budget.snapshot(),
            accounting=budget,
            random_seed=int(seed) if seed is not None else None,
            metadata=metadata,
            raw_objective=accepted.raw_objective if accepted is not None else raw_obj,
            accepted_objective=accepted,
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
            return ResourceReservation(
                estimated_cost_usd=None, upper_bound=False, method="unavailable"
            )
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
        previous = budget.binding_limit or {}
        if (previous.get("reason"), previous.get("detail")) != (
            exhaustion.stop_reason.value,
            exhaustion.detail,
        ):
            previous = {}
        budget.binding_limit = {
            **previous,
            **exhaustion.metadata,
            "reason": exhaustion.stop_reason.value,
            "detail": exhaustion.detail,
        }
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

    def _cancel(
        self, run_id: UUID, owner: str, budget: BudgetGuard | None = None
    ) -> ExecutionOutcome:
        return self._terminal(
            run_id,
            owner,
            RunStatus.CANCELLED,
            StopReason.USER_CANCELLED,
            budget,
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
