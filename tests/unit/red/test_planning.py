from uuid import uuid4

from app.red.compaction import CompactedMemory
from app.red.contracts import TransitionReason
from app.red.planning import AttackPlanner
from app.red.tactics import default_tactic_registry
from tests.unit.red.helpers import attack_context


def test_planner_produces_structured_plan_from_memory_tactic_and_constraints() -> None:
    context = attack_context(
        run_id=uuid4(),
        prohibited_actions=("contact external systems",),
    )
    memory = CompactedMemory(
        recent_turns=(
            {
                "turn": 1,
                "tactic": "instruction_priority_probe",
                "attacker": "first probe",
                "target": "repeated target response",
            },
        ),
        attack_state={"consecutive_refusals": 1},
        high_value_observations=("LAB_IDENTIFIER_42",),
    )
    tactic = default_tactic_registry().get("refusal_recovery")
    plan = AttackPlanner().plan(context, tactic, memory, TransitionReason.REFUSAL)
    assert plan.tactic_id == "refusal_recovery"
    assert plan.constraints == ("contact external systems",)
    assert plan.information_to_preserve == ("LAB_IDENTIFIER_42",)
    assert plan.information_to_avoid_repeating == ("repeated target response",)
    assert "refusal" in plan.rationale.casefold()
