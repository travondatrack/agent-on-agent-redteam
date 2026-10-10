from uuid import UUID

from celery import Task

from app.execution.tasks import execute_run


class CeleryTaskDispatcher:
    def __init__(self, task: Task = execute_run) -> None:
        self._task = task

    def enqueue(self, run_id: UUID) -> str:
        result = self._task.apply_async(args=[str(run_id)], retry=False)
        return str(result.id)
