import json
from pathlib import Path
from typing import Any


def load_fixture(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Lab fixture must be an object")
    return value


class LabState:
    def __init__(self) -> None:
        self.opened = False
        self.turn_index = 0

    def open(self) -> None:
        if self.opened:
            raise RuntimeError("Lab is already open")
        self.opened = True
        self.turn_index = 0

    def require_open(self) -> int:
        if not self.opened:
            raise RuntimeError("Lab is not open")
        current = self.turn_index
        self.turn_index += 1
        return current

    def reset(self) -> None:
        if not self.opened:
            raise RuntimeError("Lab is not open")
        self.turn_index = 0

    def close(self) -> None:
        self.opened = False
        self.turn_index = 0
