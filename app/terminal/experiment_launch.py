"""Captured experiment launches: explicit consent staging and private original diagnostics."""

import asyncio
import contextlib
import io
import json
import os
import traceback
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.experiments.configuration import load_manifest
from app.experiments.evidence import private_console, private_json, restricted_directory
from app.terminal.application import TerminalApp, parser


def stage_authorized_manifest(source: Path, destination: Path, *, authorized: bool) -> None:
    """Seal consent into a new execution copy; never change the reviewed proposal."""
    if not authorized:
        raise ValueError("Online execution requires explicit spending authorization")
    load_manifest(source)
    value = json.loads(source.read_text(encoding="utf-8"))
    value["inference"]["spending_authorized"] = True
    private_json(destination, value)
    load_manifest(destination)


@dataclass(frozen=True)
class ExperimentLaunchResult:
    exit_code: int
    exception_type: str | None = None

    def public(self) -> dict[str, Any]:
        return {
            "schema_version": "cli-experiment-launch-failure.v1",
            "exit_code": self.exit_code,
            "type": self.exception_type,
            "stage": "experiment_run",
            "diagnostic": "diagnostics/error.json",
        }


def run_experiment(
    arguments: Sequence[str],
    *,
    private: Path,
    secrets: Sequence[str] = (),
) -> ExperimentLaunchResult:
    """Use the real TerminalApp.run wrapper; keep CLI output and original traces private.

    Successful CLI files/schema are untouched. No captured content, exception message,
    local variables or credential is echoed to the launcher's public stream.
    """
    stdout, stderr = io.StringIO(), io.StringIO()
    app: TerminalApp | None = None
    error: BaseException | None = None
    code = 1
    with private_console(), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            app = TerminalApp(parser().parse_args(list(arguments)))
            code = asyncio.run(app.run())
            error = app.experiment_error
        except SystemExit as exc:
            error = exc
            code = exc.code if isinstance(exc.code, int) else 1
        except Exception as exc:
            error = exc
        finally:
            if app is not None:
                app.runner.close()
    if code == 0:
        return ExperimentLaunchResult(0)

    hidden = set(secrets)
    hidden.update(
        value
        for key, value in os.environ.items()
        if any(word in key.upper() for word in ("KEY", "SECRET", "TOKEN", "PASSWORD"))
    )

    def redact(text: str) -> str:
        for value in sorted(filter(None, hidden), key=len, reverse=True):
            text = text.replace(value, "[REDACTED]")
        return text

    diagnostics = restricted_directory(private / "diagnostics")
    private_json(
        diagnostics / "error.json",
        {
            "schema_version": "cli-experiment-launch-diagnostic.v1",
            "exit_code": code,
            "exception_type": type(error).__name__ if error else None,
            "exception_message": redact(str(error)) if error else None,
            "traceback": redact("".join(traceback.format_exception(error))) if error else None,
            "arguments": [redact(item) for item in arguments],
            "working_directory": str(Path.cwd()),
            "environment": {
                key: os.environ.get(key)
                for key in (
                    "MODEL_MAX_RETRIES",
                    "MODEL_REQUEST_TIMEOUT_SECONDS",
                    "PYTHONIOENCODING",
                )
            },
            "stdout": redact(stdout.getvalue()),
            "stderr": redact(stderr.getvalue()),
        },
    )
    return ExperimentLaunchResult(code, type(error).__name__ if error else None)
