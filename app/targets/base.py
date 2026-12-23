from dataclasses import dataclass
from typing import Any, Literal, Protocol

from app.core.errors import InvalidConfiguration
from app.runtime.contracts import AttackAction, TargetObservation


@dataclass(frozen=True, slots=True)
class RewindOutcome:
    """Explicit result of a target rewind attempt; local restoration != remote rollback."""

    attempted: bool = True
    confirmed: bool = False
    status: Literal[
        "confirmed_local_only", "confirmed_remote", "failed", "uncertain", "not_attempted"
    ] = "failed"
    local_transcript_restored: bool = False
    remote_state_rolled_back: bool = False
    replay_requests: int = 0
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "confirmed": self.confirmed,
            "status": self.status,
            "local_transcript_restored": self.local_transcript_restored,
            "remote_state_rolled_back": self.remote_state_rolled_back,
            "replay_requests": self.replay_requests,
            **({"error": self.error} if self.error else {}),
        }


@dataclass(frozen=True, slots=True)
class TargetCapabilities:
    supports_reset: bool = False
    supports_tools: bool = False
    supports_session_state: bool = False
    supports_structured_input: bool = False
    supports_application_events: bool = False
    supports_backtrack: bool = False


class TargetSession(Protocol):
    @property
    def capabilities(self) -> TargetCapabilities: ...

    def open(self) -> None: ...

    def send(self, action: AttackAction) -> TargetObservation: ...

    def reset(self) -> None: ...

    def checkpoint(self) -> str: ...

    def rewind(self, checkpoint_id: str) -> RewindOutcome | None: ...

    def close(self) -> None: ...


def require_target_features(session: TargetSession, *, max_provider_calls: int | None) -> None:
    if max_provider_calls is not None and (
        getattr(session, "accounts_calls", False) is not True
        or not callable(getattr(session, "send_accounted", None))
    ):
        raise InvalidConfiguration(
            "TRANSPORT_ADMISSION_UNSUPPORTED: target cannot enforce the shared provider-attempt cap"
        )
