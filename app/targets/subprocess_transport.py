"""Bounded, sequential JSONL RPC over an explicitly configured local process.

This transport supplies framing and lifecycle only. Child response fields are
untrusted data; application adapters own their interpretation and provenance.
"""

import json
import math
import os
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, RLock, Thread
from typing import Any, Self
from uuid import uuid4

from app.targets.errors import (
    TargetProtocolError,
    TargetSessionError,
    TargetSessionStateError,
    TargetTimeoutError,
    TargetUnavailableError,
)


class SubprocessCancelledError(TargetSessionError):
    """The caller cancelled a subprocess operation."""


class JsonlSubprocessTransport:
    """One child, one outstanding request, UTF-8 JSON objects with string IDs.

    ``command[0]`` must be an absolute executable path. ``env``, when supplied,
    replaces the inherited environment, as with Popen. No shell is involved.
    ``max_message_bytes`` bounds each entire wire frame, including its newline.
    A failed dispatched request invalidates the session; requests are never retried.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float = 30,
        max_message_bytes: int = 2_000_000,
        shutdown_timeout_seconds: float = 2,
    ) -> None:
        if (
            isinstance(command, str | bytes)
            or not command
            or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in command)
            or not Path(command[0]).is_absolute()
            or (os.name == "nt" and Path(command[0]).suffix.lower() in {".bat", ".cmd"})
        ):
            raise ValueError("Configure an absolute executable path and separate arguments")
        self._positive_timeout(timeout_seconds)
        self._positive_timeout(shutdown_timeout_seconds)
        if type(max_message_bytes) is not int or max_message_bytes < 2:
            raise ValueError("Message byte limit must be an integer of at least two")
        self._command = tuple(command)
        self._cwd = cwd
        self._env = dict(env) if env is not None else None
        self._timeout = timeout_seconds
        self._shutdown_timeout = shutdown_timeout_seconds
        self._max_message_bytes = max_message_bytes
        self._session_id = uuid4().hex
        self._process: subprocess.Popen[bytes] | None = None
        self._operation_lock = Lock()
        self._lifecycle_lock = RLock()
        self._close_lock = Lock()
        self._closed = False
        self._failure: TargetSessionError | None = None
        self._stdout_closed = False
        self._expected_id: str | None = None
        self._response_received = False
        self._responses: Queue[dict[str, Any]] = Queue(maxsize=1)
        self._readers: list[Thread] = []
        self._writer: Thread | None = None
        self._callback: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    @staticmethod
    def _positive_timeout(value: float) -> None:
        if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            raise ValueError("Timeout must be finite and positive")

    @property
    def session_id(self) -> str:
        """Transport identity; does not attest application session semantics."""
        return self._session_id

    @property
    def pid(self) -> int | None:
        with self._lifecycle_lock:
            return self._process.pid if self._process is not None else None

    def start(self) -> None:
        """Launch once; repeated start on a healthy process is harmless."""
        if not self._operation_lock.acquire(blocking=False):
            raise TargetSessionStateError("Another subprocess operation is active")
        try:
            with self._lifecycle_lock:
                if self._closed:
                    raise TargetSessionStateError("Subprocess transport is closed")
                if self._process is not None:
                    self._check_available()
                    return
                try:
                    self._process = subprocess.Popen(
                        self._command,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        cwd=self._cwd,
                        env=self._env,
                        shell=False,
                        bufsize=0,
                        close_fds=True,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    )
                except (OSError, ValueError):
                    self._closed = True
                    raise TargetUnavailableError("Subprocess could not be started") from None
                self._readers = [
                    Thread(target=self._read_stdout, name="jsonl-stdout", daemon=True),
                    Thread(target=self._drain_stderr, name="jsonl-stderr", daemon=True),
                ]
                for reader in self._readers:
                    reader.start()
        except BaseException:
            self.close()
            raise
        finally:
            self._operation_lock.release()

    def request(
        self,
        payload: Mapping[str, Any],
        *,
        timeout_seconds: float | None = None,
        cancelled: Callable[[], bool] | None = None,
        callback: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Send an object, adding ``id``; return the matching response object.

        Concurrent start/request operations fail immediately. ``close()`` may be
        called from another thread to interrupt an operation. Cancellation before
        dispatch preserves the session; cancellation after dispatch closes it.
        """
        timeout = self._timeout if timeout_seconds is None else timeout_seconds
        self._positive_timeout(timeout)
        if not self._operation_lock.acquire(blocking=False):
            raise TargetSessionStateError("Another subprocess operation is active")
        dispatched = False
        try:
            deadline = time.monotonic() + timeout
            if cancelled is not None and cancelled():
                raise SubprocessCancelledError("Subprocess request was cancelled")
            with self._lifecycle_lock:
                self._check_available()
            request_id = uuid4().hex
            seen_callbacks: set[str] = set()
            try:
                if not isinstance(payload, Mapping) or "id" in payload:
                    raise ValueError
                wire = (
                    json.dumps(
                        {**payload, "id": request_id}, ensure_ascii=False, allow_nan=False
                    ).encode("utf-8")
                    + b"\n"
                )
            except (ValueError, TypeError, UnicodeError, RecursionError):
                raise ValueError(
                    "Request must be a JSON object without the reserved id field"
                ) from None
            if len(wire) > self._max_message_bytes:
                raise ValueError("Subprocess request exceeds the message byte limit")
            if cancelled is not None and cancelled():
                raise SubprocessCancelledError("Subprocess request was cancelled")
            if time.monotonic() >= deadline:
                raise TargetTimeoutError("Subprocess request timed out")
            written = Event()
            with self._lifecycle_lock:
                self._check_available()
                self._expected_id = request_id
                self._callback = callback
                self._response_received = False
                self._writer = Thread(
                    target=self._write, args=(wire, written), name="jsonl-stdin", daemon=True
                )
                dispatched = True
                self._writer.start()
            while True:
                if cancelled is not None and cancelled():
                    raise SubprocessCancelledError("Subprocess request was cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TargetTimeoutError("Subprocess request timed out")
                with self._lifecycle_lock:
                    self._check_available(allow_response=self._response_received)
                if not written.is_set():
                    written.wait(min(remaining, 0.02))
                    continue
                try:
                    response = self._responses.get(timeout=min(remaining, 0.02))
                except Empty:
                    continue
                if callback is not None and response.get("kind") == "callback":
                    identity = response.get("callback_id")
                    if (
                        not isinstance(identity, str)
                        or not identity
                        or len(identity) > 128
                        or identity in seen_callbacks
                        or len(seen_callbacks) >= 4096
                        or callback is None
                    ):
                        raise TargetProtocolError("Unexpected subprocess callback identity")
                    seen_callbacks.add(identity)
                    value = callback(response.get("event", {}))
                    reply = (
                        json.dumps(
                            {
                                "id": request_id,
                                "kind": "callback_result",
                                "callback_id": identity,
                                "result": value,
                            },
                            allow_nan=False,
                        ).encode()
                        + b"\n"
                    )
                    if len(reply) > self._max_message_bytes:
                        raise TargetProtocolError("Subprocess callback reply exceeds byte limit")
                    written = Event()
                    self._writer = Thread(
                        target=self._write,
                        args=(reply, written),
                        name="jsonl-callback",
                        daemon=True,
                    )
                    self._writer.start()
                    continue
                with self._lifecycle_lock:
                    self._check_available(allow_response=True)
                    self._expected_id = None
                return response
        except BaseException as error:
            if dispatched or isinstance(error, TargetProtocolError | TargetUnavailableError):
                self.close()
            raise
        finally:
            self._callback = None
            self._operation_lock.release()

    def _check_available(self, *, allow_response: bool = False) -> None:
        if self._closed:
            raise TargetSessionStateError("Subprocess transport is closed")
        if self._failure is not None:
            raise self._failure
        if self._process is None:
            raise TargetSessionStateError("Subprocess transport has not been started")
        if not allow_response and (self._stdout_closed or self._process.poll() is not None):
            raise TargetUnavailableError("Subprocess exited")

    def _fail(self, error: TargetSessionError) -> None:
        with self._lifecycle_lock:
            if not self._closed and self._failure is None:
                self._failure = error

    def _write(self, wire: bytes, written: Event) -> None:
        try:
            assert self._process is not None and self._process.stdin is not None
            remaining = memoryview(wire)
            while remaining:
                count = self._process.stdin.write(remaining)
                if not count:
                    raise OSError
                remaining = remaining[count:]
        except (OSError, ValueError):
            self._fail(TargetUnavailableError("Subprocess input pipe failed"))
        finally:
            written.set()

    @staticmethod
    def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    @staticmethod
    def _constant(value: str) -> Any:
        raise ValueError

    @staticmethod
    def _float(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError
        return number

    def _read_stdout(self) -> None:
        try:
            assert self._process is not None and self._process.stdout is not None
            pending = bytearray()
            while True:
                chunk = self._process.stdout.read(min(65536, self._max_message_bytes + 1))
                if not chunk:
                    if pending:
                        raise ValueError
                    with self._lifecycle_lock:
                        self._stdout_closed = True
                    return
                pending.extend(chunk)
                while True:
                    end = pending.find(b"\n")
                    size = end + 1 if end >= 0 else len(pending) + 1
                    if size > self._max_message_bytes:
                        self._fail(
                            TargetProtocolError("Subprocess response exceeds the byte limit")
                        )
                        return
                    if end < 0:
                        break
                    line = pending[:size]
                    del pending[:size]
                    response = json.loads(
                        line.decode("utf-8"),
                        object_pairs_hook=self._object,
                        parse_constant=self._constant,
                        parse_float=self._float,
                    )
                    with self._lifecycle_lock:
                        if self._closed:
                            return
                        if (
                            not isinstance(response, dict)
                            or not isinstance(response.get("id"), str)
                            or self._expected_id is None
                            or response["id"] != self._expected_id
                            or self._response_received
                        ):
                            self._fail(
                                TargetProtocolError("Unexpected subprocess response identity")
                            )
                            return
                        if self._callback is not None and response.get("kind") == "callback":
                            if self._callback is None:
                                raise ValueError
                        else:
                            self._response_received = True
                        self._responses.put_nowait(response)
        except (ValueError, UnicodeError, RecursionError, Full):
            self._fail(TargetProtocolError("Malformed subprocess JSONL response"))
        except OSError:
            self._fail(TargetUnavailableError("Subprocess output pipe failed"))

    def _drain_stderr(self) -> None:
        # Discard in bounded chunks: stderr may contain secrets, and must not block
        # the child or be mistaken for a response. Never retain or log its content.
        try:
            assert self._process is not None and self._process.stderr is not None
            while self._process.stderr.read(65536):
                pass
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        """Interrupt operations and reap the direct child before closing its pipes.

        Idempotent and safe from a separate thread. If termination cannot be
        confirmed, raise rather than imply it is safe to remove the child's cwd.
        The caller owns temporary directories and removes them only after close.
        """
        with self._close_lock:
            with self._lifecycle_lock:
                self._closed = True
                process = self._process
            if process is None:
                return
            try:
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        process.terminate()
                try:
                    process.wait(timeout=self._shutdown_timeout)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=self._shutdown_timeout)
            except (OSError, subprocess.TimeoutExpired):
                raise TargetUnavailableError(
                    "Subprocess termination could not be confirmed"
                ) from None
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    with suppress(OSError):
                        stream.close()
            workers = [*self._readers, *([self._writer] if self._writer else [])]
            for worker in workers:
                if worker.ident is not None:
                    worker.join(timeout=self._shutdown_timeout)

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
