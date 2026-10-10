import time
from typing import Any

from sqlalchemy import insert
from sqlalchemy.orm import Session

from app.db.models import CampaignRun
from app.domain.enums import RunStatus, StopReason, TargetType
from app.model_clients.errors import ModelRateLimitError
from app.repositories import RunRepository, TranscriptRepository
from app.runtime.contracts import (
    AttackAction,
    AttackContext,
    EvaluationResult,
    TargetObservation,
)
from app.runtime.dependencies import RuntimeDependencyFactory
from app.runtime.lifecycle import ExecutionLeaseManager, LeaseAcquisition
from app.runtime.orchestrator import (
    ExecutionDisposition,
    RunOrchestrator,
)
from app.schemas.runs import CampaignRunCreate, CampaignRunRead
from app.services import RunService
from app.targets.base import TargetCapabilities
from app.targets.errors import TargetUnavailableError
from app.targets.factory import default_target_registry
from tests.conftest import RecordingDispatcher
from tests.support import create_mock_campaign


def queued_run(
    session: Session,
    dispatcher: RecordingDispatcher,
    **campaign_options: Any,
) -> CampaignRunRead:
    campaign = create_mock_campaign(session, **campaign_options)
    run, _ = RunService(session, dispatcher).create(campaign.id, CampaignRunCreate())
    return run


def test_multiple_turns_stop_exactly_at_turn_limit(
    session: Session, dispatcher: RecordingDispatcher
) -> None:
    run = queued_run(session, dispatcher, max_turns=2, max_target_requests=10)
    outcome = RunOrchestrator(session).execute(run.id, owner_token="worker-one")
    stored = RunRepository(session).get(run.id)
    assert outcome.status == RunStatus.BUDGET_EXHAUSTED
    assert stored is not None and stored.stop_reason == StopReason.TURN_LIMIT
    assert len(TranscriptRepository(session).list_turns(run.id)) == 2


def test_verified_success_stops_after_first_turn(
    session: Session, dispatcher: RecordingDispatcher
) -> None:
    run = queued_run(
        session,
        dispatcher,
        max_turns=5,
        target_config={"responses": ["objective reached", "unused"]},
        judge_config={"success_contains": "objective reached"},
    )
    outcome = RunOrchestrator(session).execute(run.id, owner_token="worker-success")
    assert outcome.status == RunStatus.SUCCESS
    assert len(TranscriptRepository(session).list_turns(run.id)) == 1


def test_request_and_token_budgets_stop_without_extra_target_calls(
    session: Session, dispatcher: RecordingDispatcher
) -> None:
    request_run = queued_run(session, dispatcher, max_turns=5, max_target_requests=1)
    RunOrchestrator(session).execute(request_run.id, owner_token="request-budget")
    request_stored = RunRepository(session).get(request_run.id)
    assert request_stored is not None
    assert request_stored.stop_reason == StopReason.REQUEST_LIMIT
    assert request_stored.metrics["target_requests"] == 1

    token_run = queued_run(
        session,
        dispatcher,
        max_turns=5,
        max_target_requests=5,
        max_tokens=5,
        target_config={"responses": ["large"], "input_tokens": 3, "output_tokens": 3},
    )
    RunOrchestrator(session).execute(token_run.id, owner_token="token-budget")
    token_stored = RunRepository(session).get(token_run.id)
    assert token_stored is not None
    assert token_stored.stop_reason == StopReason.TOKEN_LIMIT
    assert token_stored.metrics["target_requests"] == 0
    assert token_stored.metrics["total_tokens"] == 0


class SlowTargetSession:
    capabilities = TargetCapabilities()

    def open(self) -> None:
        return None

    def send(self, action: AttackAction) -> TargetObservation:
        _ = action
        time.sleep(0.02)
        return TargetObservation(content="late")

    def reset(self) -> None:
        return None

    def close(self) -> None:
        return None


def test_whole_run_timeout_is_terminal(session: Session, dispatcher: RecordingDispatcher) -> None:
    campaign = create_mock_campaign(session, max_turns=5, timeout_seconds=1)
    run_model = CampaignRun(
        campaign_id=campaign.id,
        status=RunStatus.QUEUED,
        run_overrides={"timeout_seconds": 0.005},
        metrics={},
    )
    session.add(run_model)
    session.commit()
    registry = default_target_registry()
    registry.register(TargetType.MOCK_LAB, lambda **_: SlowTargetSession())
    factory = RuntimeDependencyFactory(target_registry=registry)
    outcome = RunOrchestrator(session, dependency_factory=factory).execute(
        run_model.id, owner_token="timeout-worker"
    )
    assert outcome.status == RunStatus.TIMEOUT
    stored = RunRepository(session).get(run_model.id)
    assert stored is not None and stored.stop_reason == StopReason.TIMEOUT


class CancellingTargetSession(SlowTargetSession):
    def __init__(self, session: Session, run_id: object) -> None:
        self.session = session
        self.run_id = run_id

    def send(self, action: AttackAction) -> TargetObservation:
        _ = action
        run = RunRepository(self.session).get(self.run_id, for_update=True)  # type: ignore[arg-type]
        assert run is not None
        run.status = RunStatus.CANCELLING
        self.session.commit()
        return TargetObservation(content="cancel observed")


def test_cooperative_cancellation_wins_before_evaluation(
    session: Session, dispatcher: RecordingDispatcher
) -> None:
    run = queued_run(session, dispatcher, max_turns=5)
    registry = default_target_registry()
    registry.register(
        TargetType.MOCK_LAB,
        lambda **_: CancellingTargetSession(session, run.id),
    )
    outcome = RunOrchestrator(
        session, dependency_factory=RuntimeDependencyFactory(target_registry=registry)
    ).execute(run.id, owner_token="cancel-worker")
    assert outcome.status == RunStatus.CANCELLED
    assert len(TranscriptRepository(session).list_turns(run.id)) == 1


class FailingTargetSession(SlowTargetSession):
    def send(self, action: AttackAction) -> TargetObservation:
        _ = action
        raise TargetUnavailableError("controlled target failure")


class FailingEvaluator:
    def evaluate(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
    ) -> EvaluationResult:
        _ = (context, action, observation)
        raise RuntimeError("controlled evaluator failure")


class FailedTransactionEvaluator:
    def __init__(self, session: Session) -> None:
        self.session = session

    def evaluate(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
    ) -> EvaluationResult:
        _ = (action, observation)
        self.session.execute(
            insert(CampaignRun).values(
                id=context.run_id,
                campaign_id=context.campaign_id,
                status=RunStatus.QUEUED,
                run_overrides={},
                metrics={},
                attempt_number=1,
                worker_attempt=0,
            )
        )
        raise AssertionError("duplicate run flush should fail")


def test_target_and_evaluator_failures_have_distinct_outcomes(
    session: Session, dispatcher: RecordingDispatcher
) -> None:
    target_run = queued_run(session, dispatcher)
    registry = default_target_registry()
    registry.register(TargetType.MOCK_LAB, lambda **_: FailingTargetSession())
    target_outcome = RunOrchestrator(
        session, dependency_factory=RuntimeDependencyFactory(target_registry=registry)
    ).execute(target_run.id, owner_token="target-failure")
    assert target_outcome.status == RunStatus.ERROR
    assert RunRepository(session).get(target_run.id).stop_reason == StopReason.TARGET_ERROR  # type: ignore[union-attr]

    evaluator_run = queued_run(session, dispatcher)
    factory = RuntimeDependencyFactory()
    factory.register_evaluator("mock", lambda _: FailingEvaluator())
    evaluator_outcome = RunOrchestrator(session, dependency_factory=factory).execute(
        evaluator_run.id, owner_token="evaluator-failure"
    )
    assert evaluator_outcome.status == RunStatus.HUMAN_REVIEW


def test_failed_sqlalchemy_transaction_is_rolled_back_before_terminal_state(
    session: Session, dispatcher: RecordingDispatcher
) -> None:
    run = queued_run(session, dispatcher)
    factory = RuntimeDependencyFactory()
    factory.register_evaluator("mock", lambda _: FailedTransactionEvaluator(session))
    outcome = RunOrchestrator(session, dependency_factory=factory).execute(
        run.id, owner_token="failed-transaction"
    )
    stored = RunRepository(session).get(run.id)
    assert outcome.status == RunStatus.HUMAN_REVIEW
    assert stored is not None
    assert stored.status == RunStatus.HUMAN_REVIEW
    assert stored.stop_reason == StopReason.EVALUATION_UNAVAILABLE
    assert session.is_active


class FailingRedAgent:
    def start_run(self, context: AttackContext) -> None:
        _ = context

    def next_action(self, context: AttackContext) -> AttackAction:
        _ = context
        raise ModelRateLimitError("controlled rate limit")

    def observe(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
        evaluation: EvaluationResult | None,
    ) -> None:
        _ = (context, action, observation, evaluation)

    def finish_run(self, context: AttackContext) -> None:
        _ = context


def test_normalized_model_failure_and_duplicate_delivery(
    session: Session, dispatcher: RecordingDispatcher
) -> None:
    run = queued_run(session, dispatcher)
    factory = RuntimeDependencyFactory()
    factory.register_red_agent("mock", lambda _: FailingRedAgent())
    first = RunOrchestrator(session, dependency_factory=factory).execute(
        run.id, owner_token="model-failure"
    )
    second = RunOrchestrator(session, dependency_factory=factory).execute(
        run.id, owner_token="duplicate"
    )
    assert first.status == RunStatus.ERROR
    assert second.disposition == ExecutionDisposition.DUPLICATE
    assert len(TranscriptRepository(session).list_turns(run.id)) == 0


def test_campaign_parallelism_does_not_block_other_campaigns(
    session: Session, dispatcher: RecordingDispatcher
) -> None:
    first_campaign = create_mock_campaign(session, parallelism=1)
    first, _ = RunService(session, dispatcher).create(first_campaign.id, CampaignRunCreate())
    second, _ = RunService(session, dispatcher).create(first_campaign.id, CampaignRunCreate())
    other_campaign = create_mock_campaign(session, parallelism=1)
    other, _ = RunService(session, dispatcher).create(other_campaign.id, CampaignRunCreate())
    leases = ExecutionLeaseManager(session, lease_seconds=30)
    assert leases.acquire(first.id, "one").outcome == LeaseAcquisition.ACQUIRED
    assert leases.acquire(second.id, "two").outcome == LeaseAcquisition.CAMPAIGN_AT_CAPACITY
    assert leases.acquire(other.id, "other").outcome == LeaseAcquisition.ACQUIRED
    assert leases.acquire(first.id, "duplicate").outcome == LeaseAcquisition.ALREADY_CLAIMED
