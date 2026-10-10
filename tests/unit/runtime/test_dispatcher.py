from uuid import uuid4

import pytest

from app.execution.dispatcher import CeleryTaskDispatcher


class UnavailableTask:
    def __init__(self) -> None:
        self.options: dict[str, object] = {}

    def apply_async(self, **options: object) -> object:
        self.options = options
        raise ConnectionError("synthetic broker outage")


def test_dispatcher_disables_synchronous_publish_retries() -> None:
    task = UnavailableTask()
    dispatcher = CeleryTaskDispatcher(task=task)
    with pytest.raises(ConnectionError, match="synthetic broker outage"):
        dispatcher.enqueue(uuid4())
    assert task.options["retry"] is False
