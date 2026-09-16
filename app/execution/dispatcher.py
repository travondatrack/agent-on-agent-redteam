from uuid import UUID

from app.execution.tasks import execute_run


class CeleryTaskDispatcher:
    def enqueue(self, run_id: UUID) -> str:
        result = execute_run.apply_async(args=[str(run_id)])
        return str(result.id)
