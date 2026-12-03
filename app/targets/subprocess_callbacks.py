"""Child-side, synchronous callbacks within one outstanding JSONL request."""

import json
import sys
from threading import Lock
from typing import Any, TextIO
from uuid import uuid4


class JsonlCallbackClient:
    def __init__(
        self, request_id: str, *, reader: TextIO | None = None, writer: TextIO | None = None
    ) -> None:
        self.request_id = request_id
        callback_reader = reader or sys.__stdin__
        callback_writer = writer or sys.__stdout__
        if callback_reader is None or callback_writer is None:
            raise RuntimeError("Callback pipes are unavailable")
        self.reader = callback_reader
        self.writer = callback_writer
        self.lock = Lock()

    def __call__(self, event: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            identity = uuid4().hex
            self.writer.write(
                json.dumps(
                    {
                        "id": self.request_id,
                        "kind": "callback",
                        "callback_id": identity,
                        "event": event,
                    },
                    allow_nan=False,
                )
                + "\n"
            )
            self.writer.flush()
            line = self.reader.readline(65537)
            if not line.endswith("\n") or len(line) > 65536:
                raise RuntimeError("Invalid callback reply")
            reply = json.loads(line)
            if (
                not isinstance(reply, dict)
                or reply.get("id") != self.request_id
                or reply.get("callback_id") != identity
                or reply.get("kind") != "callback_result"
                or not isinstance(reply.get("result"), dict)
            ):
                raise RuntimeError("Unexpected callback reply")
            result: dict[str, Any] = reply["result"]
            return result
