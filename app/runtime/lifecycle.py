from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.errors import InvalidStateTransition, ResourceNotFound, RunAlreadyExecuting
from app.db.models import CampaignRun
from app.domain.enums import RunStatus, StopReason
from app.domain.state_machine import can_transition, is_terminal
from app.repositories import CampaignRepository, RunRepository


class LeaseAcquisition(StrEnum):
    ACQUIRED = "ACQUIRED"
    CAMPAIGN_AT_CAPACITY = "CAMPAIGN_AT_CAPACITY"
    ALREADY_CLAIMED = "ALREADY_CLAIMED"
    TERMINAL = "TERMINAL"


@dataclass(frozen=True, slots=True)
class LeaseResult:
    outcome: LeaseAcquisition
    status: RunStatus


class RunLifecycleManager:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.runs = RunRepository(session)

    def transition(
        self,
        run_id: UUID,
        to_status: RunStatus,
        *,
        owner_token: str | None = None,
        stop_reason: StopReason | None = None,
        failure_reason: str | None = None,
        last_error: str | None = None,
    ) -> CampaignRun:
        run = self.runs.get(run_id, for_update=True)
        if run is None:
            raise ResourceNotFound(f"Run {run_id} was not found")
        if owner_token is not None and run.execution_owner_token != owner_token:
            raise RunAlreadyExecuting("Execution ownership does not match the active lease")
        if run.status == to_status:
            return run
        if not can_transition(run.status, to_status):
            raise InvalidStateTransition(
                f"Run cannot transition from {run.status.value} to {to_status.value}"
            )
        run.status = to_status
        if stop_reason is not None:
            run.stop_reason = stop_reason
        if failure_reason is not None:
            run.failure_reason = failure_reason[:2000]
        if last_error is not None:
            run.last_error = last_error[:2000]
        elif failure_reason is not None:
            run.last_error = failure_reason[:2000]
        if is_terminal(to_status):
            run.ended_at = datetime.now(UTC)
            run.execution_owner_token = None
            run.lease_expires_at = None
        self.session.commit()
        return run


class ExecutionLeaseManager:
    def __init__(self, session: Session, *, lease_seconds: int) -> None:
        self.session = session
        self.lease_seconds = lease_seconds
        self.runs = RunRepository(session)
        self.campaigns = CampaignRepository(session)

    def acquire(self, run_id: UUID, owner_token: str) -> LeaseResult:
        run = self.runs.get(run_id, for_update=True)
        if run is None:
            raise ResourceNotFound(f"Run {run_id} was not found")
        if is_terminal(run.status):
            self.session.rollback()
            return LeaseResult(LeaseAcquisition.TERMINAL, run.status)
        if run.status != RunStatus.QUEUED:
            self.session.rollback()
            return LeaseResult(LeaseAcquisition.ALREADY_CLAIMED, run.status)
        campaign = self.campaigns.get(run.campaign_id, for_update=True)
        if campaign is None:
            raise ResourceNotFound(f"Campaign {run.campaign_id} was not found")
        if self.runs.count_active(campaign.id, excluding_run_id=run.id) >= campaign.parallelism:
            self.session.rollback()
            return LeaseResult(LeaseAcquisition.CAMPAIGN_AT_CAPACITY, run.status)
        now = datetime.now(UTC)
        run.status = RunStatus.RUNNING
        run.execution_owner_token = owner_token
        run.started_at = run.started_at or now
        run.heartbeat_at = now
        run.lease_expires_at = now + timedelta(seconds=self.lease_seconds)
        run.worker_attempt += 1
        self.session.commit()
        return LeaseResult(LeaseAcquisition.ACQUIRED, run.status)

    def heartbeat(self, run_id: UUID, owner_token: str) -> RunStatus:
        run = self.runs.get(run_id, for_update=True)
        if run is None:
            raise ResourceNotFound(f"Run {run_id} was not found")
        if run.execution_owner_token != owner_token:
            raise RunAlreadyExecuting("Execution lease belongs to another worker")
        if run.status not in {RunStatus.RUNNING, RunStatus.CANCELLING}:
            return run.status
        now = datetime.now(UTC)
        run.heartbeat_at = now
        run.lease_expires_at = now + timedelta(seconds=self.lease_seconds)
        self.session.commit()
        return run.status

    def status(self, run_id: UUID) -> RunStatus:
        run = self.runs.get(run_id)
        if run is None:
            raise ResourceNotFound(f"Run {run_id} was not found")
        status = run.status
        self.session.commit()
        return status

    def reconcile_expired(self) -> int:
        now = datetime.now(UTC)
        count = 0
        lifecycle = RunLifecycleManager(self.session)
        expired_ids = [run.id for run in self.runs.list_expired(now)]
        self.session.commit()
        for run_id in expired_ids:
            run = self.runs.get(run_id, for_update=True)
            if (
                run is None
                or run.status not in {RunStatus.RUNNING, RunStatus.CANCELLING}
                or run.lease_expires_at is None
                or run.lease_expires_at.replace(tzinfo=UTC) >= now
            ):
                self.session.rollback()
                continue
            lifecycle.transition(
                run.id,
                RunStatus.ERROR,
                owner_token=run.execution_owner_token,
                stop_reason=StopReason.WORKER_LEASE_EXPIRED,
                failure_reason="Execution worker lease expired",
            )
            count += 1
        return count
