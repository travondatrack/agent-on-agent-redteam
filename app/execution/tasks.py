from typing import cast
from uuid import UUID

from celery import Celery, Task

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.execution.celery_app import celery_app
from app.runtime.lifecycle import ExecutionLeaseManager
from app.runtime.orchestrator import ExecutionDeferred, RunOrchestrator


def _execute_run(task: Task, run_id: str) -> dict[str, str]:
    settings = get_settings()
    with SessionLocal() as session:
        orchestrator = RunOrchestrator(session)
        try:
            outcome = orchestrator.execute(UUID(run_id), owner_token=str(task.request.id))
        except ExecutionDeferred as exc:
            raise task.retry(
                exc=exc,
                countdown=settings.worker_retry_delay_seconds,
                max_retries=None,
            ) from exc
        return {
            "run_id": run_id,
            "disposition": outcome.disposition.value,
            "status": outcome.status.value,
        }


def _reconcile_stale_runs() -> dict[str, int]:
    with SessionLocal() as session:
        count = ExecutionLeaseManager(
            session, lease_seconds=get_settings().execution_lease_seconds
        ).reconcile_expired()
    return {"reconciled": count}


def register_execution_tasks(app: Celery) -> tuple[Task, Task]:
    execute_task = cast(
        Task,
        app.task(
            bind=True,
            name="app.execution.execute_run",
            acks_late=True,
            reject_on_worker_lost=True,
            lazy=False,
        )(_execute_run),
    )
    reconcile_task = cast(
        Task,
        app.task(name="app.execution.reconcile_stale_runs", lazy=False)(
            _reconcile_stale_runs
        ),
    )
    return execute_task, reconcile_task


execute_run, reconcile_stale_runs = register_execution_tasks(celery_app)
