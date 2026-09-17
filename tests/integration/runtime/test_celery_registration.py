from uuid import uuid4

from app.execution.celery_app import celery_app, create_celery_app
from app.execution.tasks import register_execution_tasks


def test_worker_discovers_execution_tasks() -> None:
    assert "app.execution.execute_run" in celery_app.tasks
    assert "app.execution.reconcile_stale_runs" in celery_app.tasks


def test_worker_app_has_isolated_routing_and_task_registration() -> None:
    _ = celery_app.amqp
    queue = f"isolated-{uuid4().hex}"
    isolated_app = create_celery_app(
        broker_url="memory://",
        result_backend=None,
        task_default_queue=queue,
    )
    try:
        execute_run, reconcile_stale_runs = register_execution_tasks(isolated_app)

        assert isolated_app.amqp is not celery_app.amqp
        assert isolated_app.conf.task_default_queue == queue
        assert execute_run.app is isolated_app
        assert reconcile_stale_runs.app is isolated_app
        assert celery_app.conf.task_default_queue == "run-execution"
    finally:
        isolated_app.close()
