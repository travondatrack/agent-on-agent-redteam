"""Local JSON persistence and process-level write locking."""

import json
import os
import sys
from pathlib import Path
from typing import Any


def write_json_atomic(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.name != "nt":
        temporary.chmod(0o600)
    temporary.replace(path)


class ExecutionLock:
    """One local writer per data directory; the OS releases the lock on process death."""

    def __init__(self, root: Path) -> None:
        self.path = root / "execution.lock"
        self._file: Any = None

    def acquire(self) -> None:
        self._file = self.path.open("a+b")
        self._file.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._file.close()
            self._file = None
            raise ValueError(
                f"Một CLI khác đang dùng dữ liệu tại {self.path.parent}. "
                "Gõ /exit trong CLI cũ rồi mở lại; "
                "hoặc chọn --data-dir khác để chạy một phiên độc lập."
            ) from None
        try:
            # Windows byte-range locks also deny reads by another process.
            # Acquire first, including when the file has not yet been initialized.
            if os.fstat(self._file.fileno()).st_size == 0:
                self._file.write(b"0")
                self._file.flush()
        except OSError:
            self.close()
            raise

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
