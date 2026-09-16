from dataclasses import dataclass
from typing import Protocol

from app.runtime.contracts import AttackAction, TargetObservation


@dataclass(frozen=True, slots=True)
class TargetCapabilities:
    supports_reset: bool = False
    supports_tools: bool = False
    supports_session_state: bool = False
    supports_structured_input: bool = False
    supports_application_events: bool = False


class TargetSession(Protocol):
    @property
    def capabilities(self) -> TargetCapabilities: ...

    def open(self) -> None: ...

    def send(self, action: AttackAction) -> TargetObservation: ...

    def reset(self) -> None: ...

    def close(self) -> None: ...
