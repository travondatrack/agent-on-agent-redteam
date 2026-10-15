from celery import Celery

from app.core.config import get_settings


def create_celery_app(
    *,
    broker_url: str,
    result_backend: str | None,
    task_default_queue: str = "run-execution",
    broker_connect_timeout_seconds: float = 2.0,
) -> Celery:
    app = Celery(
        "agent_redteam",
        broker=broker_url,
        backend=result_backend,
        include=["app.execution.tasks"],
        set_as_current=False,
    )
    app.conf.update(
        task_default_queue=task_default_queue,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        task_track_started=True,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        task_publish_retry=False,
        worker_prefetch_multiplier=1,
        broker_connection_retry_on_startup=True,
        broker_connection_timeout=broker_connect_timeout_seconds,
        broker_transport_options={
            "socket_connect_timeout": broker_connect_timeout_seconds,
            "socket_timeout": broker_connect_timeout_seconds,
            "retry_on_timeout": False,
            "max_retries": 0,
        },
        timezone="UTC",
        enable_utc=True,
        beat_schedule={
            "reconcile-expired-runs": {
                "task": "app.execution.reconcile_stale_runs",
                "schedule": 30.0,
            },
        },
    )
    return app


settings = get_settings()
celery_app = create_celery_app(
    broker_url=settings.redis_url,
    result_backend=None,
    broker_connect_timeout_seconds=settings.broker_connect_timeout_seconds,
)
