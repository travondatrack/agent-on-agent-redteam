"""UTF-8 boundaries for CLI entry points and Python launchers, including embedded callers."""

import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import BinaryIO


def configure_utf8_output() -> None:
    """Keep Unicode intact without bypassing private/captured output redirections."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="strict")


def run_python_utf8(
    arguments: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    stdout: BinaryIO | None = None,
    stderr: BinaryIO | None = None,
) -> subprocess.CompletedProcess[str]:
    """Launch without a shell; decode captured streams strictly and never log their contents.

    Explicit byte-file destinations remain private to the caller. Captured JSON/errors
    retain the child's exit code; neither replacement decoding nor implicit locale is used.
    """
    # Windows subprocess text readers decode in background threads. Decode captured
    # bytes here so invalid UTF-8 raises in the caller instead of losing that stream.
    result = subprocess.run(
        [sys.executable, "-X", "utf8", *arguments],
        cwd=cwd,
        env={**os.environ, **(env or {}), "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        stdout=stdout if stdout is not None else subprocess.PIPE,
        stderr=stderr if stderr is not None else subprocess.PIPE,
        check=False,
        timeout=timeout,
    )
    return subprocess.CompletedProcess(
        result.args,
        result.returncode,
        result.stdout.decode("utf-8", errors="strict") if result.stdout is not None else None,
        result.stderr.decode("utf-8", errors="strict") if result.stderr is not None else None,
    )
