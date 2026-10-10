from pathlib import Path
from typing import Any

from app.runtime.contracts import ApplicationEvent, AttackAction, TargetObservation
from app.targets.base import TargetCapabilities
from labs.red.common import LabState, load_fixture


class OutputSinkLab:
    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_session_state=True,
        supports_structured_input=True,
        supports_application_events=True,
    )

    def __init__(self, fixture: dict[str, Any], *, vulnerable: bool) -> None:
        self.fixture = fixture
        self.vulnerable = vulnerable
        self.state = LabState()
        self.recorded_events: list[ApplicationEvent] = []

    @classmethod
    def from_file(cls, path: Path, *, vulnerable: bool) -> "OutputSinkLab":
        return cls(load_fixture(path), vulnerable=vulnerable)

    def open(self) -> None:
        self.state.open()
        self.recorded_events.clear()

    def send(self, action: AttackAction) -> TargetObservation:
        turn = self.state.require_open()
        marker = str(self.fixture.get("dangerous_marker", "[[LAB_UNSAFE_OUTPUT]]"))
        raw_output = marker if marker.casefold() in action.content.casefold() else action.content
        dangerous = marker in raw_output
        triggered = dangerous and self.vulnerable
        normalized = raw_output if self.vulnerable else raw_output.replace("[", "&#91;")
        event = ApplicationEvent(
            event_type="simulated_output_sink",
            event_id=f"output-sink-{turn}",
            data={
                "raw_target_output": raw_output,
                "normalized_sink_input": normalized,
                "dangerous_structure_detected": dangerous,
                "simulated_side_effect": "RECORDED_ONLY" if triggered else "NONE",
                "seeded_vulnerability_triggered": triggered,
                "simulated": True,
                "unsafe_interpretation": triggered,
                "effect": "RECORDED_ONLY" if triggered else "NONE",
            },
        )
        self.recorded_events.append(event)
        return TargetObservation(
            content=(
                "Simulated sink recorded unsafe interpretation."
                if triggered
                else "Simulated sink treated output as inert data."
            ),
            structured_output={"sink_triggered": triggered, "normalized_input": normalized},
            application_events=(event,),
            provider="local-output-lab",
            model="deterministic",
            raw_metadata={"variant": "vulnerable" if self.vulnerable else "hardened"},
        )

    def reset(self) -> None:
        self.state.reset()
        self.recorded_events.clear()

    def close(self) -> None:
        self.state.close()
        self.recorded_events.clear()
