from uuid import UUID

from celery import Task

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.execution.celery_app import celery_app
from app.runtime.lifecycle import ExecutionLeaseManager
from app.runtime.orchestrator import ExecutionDeferred, RunOrchestrator


@celery_app.task(
    bind=True,
    name="app.execution.execute_run",
    acks_late=True,
    reject_on_worker_lost=True,
)  # type: ignore[untyped-decorator]
def execute_run(task: Task, run_id: str) -> dict[str, str]:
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


@celery_app.task(name="app.execution.reconcile_stale_runs")  # type: ignore[untyped-decorator]
def reconcile_stale_runs() -> dict[str, int]:
    with SessionLocal() as session:
        count = ExecutionLeaseManager(
            session, lease_seconds=get_settings().execution_lease_seconds
        ).reconcile_expired()
    return {"reconciled": count}
