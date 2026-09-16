from collections.abc import Generator

import pytest
from celery import Celery
from sqlalchemy.orm import Session, sessionmaker

import app.execution.tasks as task_module
from app.execution.celery_app import celery_app
from app.execution.dispatcher import CeleryTaskDispatcher
from app.repositories import TranscriptRepository
from app.schemas.runs import CampaignRunCreate
from app.services import RunService
from tests.support import create_mock_campaign


@pytest.fixture
def eager_celery() -> Generator[Celery]:
    previous = {
        "task_always_eager": celery_app.conf.task_always_eager,
        "task_eager_propagates": celery_app.conf.task_eager_propagates,
        "task_store_eager_result": celery_app.conf.task_store_eager_result,
    }
    celery_app.conf.update(
        task_always_eager=True,
        task_eager_propagates=True,
        task_store_eager_result=False,
    )
    try:
        yield celery_app
    finally:
        celery_app.conf.update(**previous)


def test_celery_task_executes_orchestrator_and_persists_task_id(
    session: Session,
    session_factory: sessionmaker[Session],
    eager_celery: Celery,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ = eager_celery
    monkeypatch.setattr(task_module, "SessionLocal", session_factory)
    campaign = create_mock_campaign(
        session,
        target_config={"responses": ["verified"]},
        judge_config={"success_contains": "verified"},
    )
    run, created = RunService(session, CeleryTaskDispatcher()).create(
        campaign.id, CampaignRunCreate(idempotency_key="celery-eager")
    )
    assert created
    assert run.status.value == "SUCCESS"
    assert run.celery_task_id is not None
    assert len(TranscriptRepository(session).list_turns(run.id)) == 1

    duplicate = task_module.execute_run.apply_async(args=[str(run.id)])
    result = duplicate.get(timeout=2)
    assert result["disposition"] == "DUPLICATE"
    assert len(TranscriptRepository(session).list_turns(run.id)) == 1
