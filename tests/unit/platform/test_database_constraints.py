from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import InvalidStateTransition
from app.db.models import CampaignRun, Turn
from app.domain.enums import RunStatus
from app.repositories import RunRepository
from app.runtime.lifecycle import RunLifecycleManager
from tests.support import create_mock_campaign


def test_foreign_key_integrity_and_transaction_rollback(session: Session) -> None:
    session.add(CampaignRun(campaign_id=uuid4(), status=RunStatus.QUEUED, metrics={}))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    assert RunRepository(session).list() == []


def test_turn_index_is_unique_per_run(session: Session) -> None:
    campaign = create_mock_campaign(session)
    run = CampaignRun(campaign_id=campaign.id, status=RunStatus.QUEUED, metrics={})
    session.add(run)
    session.flush()
    session.add_all(
        [
            Turn(run_id=run.id, turn_index=1),
            Turn(run_id=run.id, turn_index=1),
        ]
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_terminal_run_cannot_transition_back_to_active(session: Session) -> None:
    campaign = create_mock_campaign(session)
    run = CampaignRun(campaign_id=campaign.id, status=RunStatus.CANCELLED, metrics={})
    session.add(run)
    session.commit()
    with pytest.raises(InvalidStateTransition):
        RunLifecycleManager(session).transition(run.id, RunStatus.RUNNING)
