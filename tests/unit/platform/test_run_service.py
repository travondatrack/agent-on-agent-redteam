import pytest
from sqlalchemy.orm import Session

from app.core.errors import DependencyUnavailable
from app.domain.enums import RunStatus, StopReason
from app.repositories import RunRepository
from app.schemas.runs import CampaignRunCreate
from app.services import RunService
from tests.conftest import RecordingDispatcher
from tests.support import create_mock_campaign


class FailingDispatcher:
    def enqueue(self, run_id: object) -> str:
        _ = run_id
        raise ConnectionError("controlled broker failure")


def test_enqueue_failure_is_durable_and_observable(session: Session) -> None:
    campaign = create_mock_campaign(session)
    with pytest.raises(DependencyUnavailable):
        RunService(session, FailingDispatcher()).create(campaign.id, CampaignRunCreate())
    runs = RunRepository(session).list(campaign_id=campaign.id)
    assert len(runs) == 1
    assert runs[0].status == RunStatus.ERROR
    assert runs[0].stop_reason == StopReason.ENQUEUE_FAILED


def test_user_retry_creates_linked_new_attempt(
    session: Session, dispatcher: RecordingDispatcher
) -> None:
    campaign = create_mock_campaign(session)
    service = RunService(session, dispatcher)
    original, _ = service.create(campaign.id, CampaignRunCreate())
    service.cancel(original.id)
    retried = service.retry(original.id)
    assert retried.id != original.id
    assert retried.retry_of_run_id == original.id
    assert retried.attempt_number == 2
    assert retried.status == RunStatus.QUEUED
