from app.execution.celery_app import celery_app


def test_worker_discovers_execution_tasks() -> None:
    assert "app.execution.execute_run" in celery_app.tasks
    assert "app.execution.reconcile_stale_runs" in celery_app.tasks
