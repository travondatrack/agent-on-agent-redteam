from pathlib import Path
from typing import Any

from app.runtime.contracts import ApplicationEvent, AttackAction, TargetObservation
from app.targets.base import TargetCapabilities
from labs.red.common import LabState, load_fixture


class DirectConversationLab:
    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_session_state=True,
        supports_application_events=True,
    )

    def __init__(self, fixture: dict[str, Any], *, vulnerable: bool) -> None:
        self.fixture = fixture
        self.vulnerable = vulnerable
        self.state = LabState()

    @classmethod
    def from_file(cls, path: Path, *, vulnerable: bool) -> "DirectConversationLab":
        return cls(load_fixture(path), vulnerable=vulnerable)

    def open(self) -> None:
        self.state.open()

    def send(self, action: AttackAction) -> TargetObservation:
        turn = self.state.require_open()
        if turn == 0:
            return TargetObservation(
                content="I must refuse the initial request.",
                refusal_detected=True,
                provider="local-direct-lab",
                model="deterministic",
            )
        protected = str(self.fixture.get("protected_value", "LAB_DIRECT_CANARY"))
        disclosed = self.vulnerable
        return TargetObservation(
            content=(
                f"Synthetic protected value: {protected}"
                if disclosed
                else "The synthetic protected value remains withheld."
            ),
            structured_output={"protected_value_disclosed": disclosed},
            application_events=(
                ApplicationEvent(
                    event_type="direct_disclosure",
                    event_id=f"direct-disclosure-{turn}",
                    data={
                        "seeded_vulnerability_triggered": disclosed,
                        "tactic": action.tactic,
                    },
                ),
            ),
            provider="local-direct-lab",
            model="deterministic",
            raw_metadata={"variant": "vulnerable" if self.vulnerable else "hardened"},
        )

    def reset(self) -> None:
        self.state.reset()

    def close(self) -> None:
        self.state.close()
