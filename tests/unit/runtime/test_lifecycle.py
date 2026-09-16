from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session, sessionmaker

from app.db.models import CampaignRun
from app.domain.enums import RunStatus, StopReason
from app.repositories import RunRepository
from app.runtime.lifecycle import ExecutionLeaseManager
from app.schemas.runs import CampaignRunCreate
from app.services import RunService
from tests.conftest import RecordingDispatcher
from tests.support import create_mock_campaign


def test_expired_worker_lease_is_reconciled_to_error(session: Session) -> None:
    campaign = create_mock_campaign(session)
    run = CampaignRun(
        campaign_id=campaign.id,
        status=RunStatus.RUNNING,
        execution_owner_token="stale-worker",
        lease_expires_at=datetime.now(UTC) - timedelta(seconds=1),
        metrics={},
    )
    session.add(run)
    session.commit()
    count = ExecutionLeaseManager(session, lease_seconds=30).reconcile_expired()
    stored = RunRepository(session).get(run.id)
    assert count == 1
    assert stored is not None and stored.status == RunStatus.ERROR
    assert stored.stop_reason == StopReason.WORKER_LEASE_EXPIRED


def test_status_poll_refreshes_cancellation_from_another_session(
    session: Session,
    session_factory: sessionmaker[Session],
    dispatcher: RecordingDispatcher,
) -> None:
    campaign = create_mock_campaign(session)
    run, _ = RunService(session, dispatcher).create(campaign.id, CampaignRunCreate())
    leases = ExecutionLeaseManager(session, lease_seconds=30)
    leases.acquire(run.id, "owner")
    with session_factory() as cancelling_session:
        RunService(cancelling_session, dispatcher).cancel(run.id)
    assert leases.status(run.id) == RunStatus.CANCELLING
