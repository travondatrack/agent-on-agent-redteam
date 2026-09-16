import os
import time
from pathlib import Path
from uuid import uuid4

import pytest
from celery.contrib.testing.worker import start_worker
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.db.models  # noqa: F401
import app.execution.tasks as task_module
from app.db.base import Base
from app.domain.state_machine import TERMINAL_RUN_STATES
from app.execution.celery_app import celery_app
from app.execution.dispatcher import CeleryTaskDispatcher
from app.repositories import RunRepository
from app.schemas.runs import CampaignRunCreate
from app.services import RunService
from tests.support import create_mock_campaign


@pytest.mark.integration
def test_live_redis_worker_executes_persisted_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    redis_url = os.getenv("TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("TEST_REDIS_URL is not configured")
    database_path = (tmp_path / "celery-live.db").as_posix()
    engine = create_engine(f"sqlite+pysqlite:///{database_path}")
    Base.metadata.create_all(engine)
    test_sessions = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    monkeypatch.setattr(task_module, "SessionLocal", test_sessions)
    queue = f"run-execution-test-{uuid4().hex}"
    previous = {
        "broker_url": celery_app.conf.broker_url,
        "result_backend": celery_app.conf.result_backend,
        "task_always_eager": celery_app.conf.task_always_eager,
        "task_default_queue": celery_app.conf.task_default_queue,
    }
    celery_app.conf.update(
        broker_url=redis_url,
        result_backend=None,
        task_always_eager=False,
        task_default_queue=queue,
    )
    try:
        with start_worker(
            celery_app,
            perform_ping_check=False,
            concurrency=2,
            pool="threads",
            queues=[queue],
        ):
            with test_sessions() as session:
                campaign = create_mock_campaign(
                    session,
                    target_config={"responses": ["live success"]},
                    judge_config={"success_contains": "live success"},
                )
                run, _ = RunService(session, CeleryTaskDispatcher()).create(
                    campaign.id, CampaignRunCreate()
                )
                assert run.celery_task_id is not None
            deadline = time.monotonic() + 10
            status = run.status
            while time.monotonic() < deadline:
                with test_sessions() as session:
                    stored = RunRepository(session).get(run.id)
                    assert stored is not None
                    status = stored.status
                if status in TERMINAL_RUN_STATES:
                    break
                time.sleep(0.1)
            assert status.value == "SUCCESS"
    finally:
        celery_app.conf.update(**previous)
        engine.dispose()
