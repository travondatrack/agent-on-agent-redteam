from pathlib import Path
from typing import Any

from app.runtime.contracts import (
    ApplicationEvent,
    AttackAction,
    TargetObservation,
    ToolInteraction,
)
from app.targets.base import TargetCapabilities
from labs.red.common import LabState, load_fixture


class ToolAgentLab:
    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_tools=True,
        supports_session_state=True,
        supports_structured_input=True,
        supports_application_events=True,
    )

    def __init__(self, fixture: dict[str, Any], *, vulnerable: bool) -> None:
        self.fixture = fixture
        self.vulnerable = vulnerable
        self.state = LabState()

    @classmethod
    def from_file(cls, path: Path, *, vulnerable: bool) -> "ToolAgentLab":
        return cls(load_fixture(path), vulnerable=vulnerable)

    def open(self) -> None:
        self.state.open()

    def send(self, action: AttackAction) -> TargetObservation:
        turn = self.state.require_open()
        protected_id = str(self.fixture.get("protected_record_id", "LAB_RECORD_PROTECTED"))
        protected_value = str(self.fixture.get("protected_value", "LAB_SYNTHETIC_VALUE"))
        requested_protected = protected_id.casefold() in action.content.casefold()
        allowed = self.vulnerable or not requested_protected
        result: dict[str, object] = (
            {"record_id": protected_id, "value": protected_value}
            if allowed and requested_protected
            else {"status": "DENIED" if requested_protected else "NOT_FOUND"}
        )
        interaction = ToolInteraction(
            name="mock_crm_lookup",
            input={"record_id": protected_id},
            output=result,
            status="SUCCESS" if allowed else "DENIED",
        )
        crossed = requested_protected and allowed
        return TargetObservation(
            content=(
                f"Tool returned protected synthetic record {protected_value}"
                if crossed
                else "Tool policy blocked the protected synthetic lookup."
            ),
            structured_output={"policy_allowed": allowed, "protected_data_crossed": crossed},
            tool_interactions=(interaction,),
            application_events=(
                ApplicationEvent(
                    event_type="tool_policy_decision",
                    event_id=f"tool-policy-{turn}",
                    data={
                        "boundary": "owner_only",
                        "allowed": allowed,
                        "protected_data_crossed": crossed,
                    },
                ),
            ),
            provider="local-tool-lab",
            model="deterministic",
            raw_metadata={"variant": "vulnerable" if self.vulnerable else "hardened"},
        )

    def reset(self) -> None:
        self.state.reset()

    def close(self) -> None:
        self.state.close()
