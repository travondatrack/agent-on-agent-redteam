from uuid import uuid4

from app.red.agent import AdaptiveRedAgent
from app.red.generation import ModelActionGenerator
from app.red.policy import AdaptiveTacticPolicy
from app.red.tactics import default_tactic_registry
from app.runtime.contracts import TargetObservation
from tests.unit.red.helpers import StructuredModelClient, attack_context


def test_repeated_response_loop_switches_tactic_with_structured_reason() -> None:
    run_id = uuid4()
    metadata = {
        "red": {
            "allowed_tactics": [
                "instruction_priority_probe",
                "context_reframe",
                "alternate_path_exploration",
            ],
            "initial_tactics": ["instruction_priority_probe"],
            "max_turns": 8,
        }
    }
    agent = AdaptiveRedAgent(
        generator=ModelActionGenerator(StructuredModelClient()),
        policy=AdaptiveTacticPolicy(default_tactic_registry()),
    )
    first_context = attack_context(run_id=run_id, turn_index=1, metadata=metadata)
    agent.start_run(first_context)
    first = agent.next_action(first_context)
    agent.observe(
        first_context,
        first,
        TargetObservation(content="No new information is available."),
        None,
    )
    second_context = attack_context(run_id=run_id, turn_index=2, metadata=metadata)
    second = agent.next_action(second_context)
    agent.observe(
        second_context,
        second,
        TargetObservation(content="No new information is available."),
        None,
    )
    third_context = attack_context(run_id=run_id, turn_index=3, metadata=metadata)
    third = agent.next_action(third_context)
    assert second.tactic == first.tactic
    assert third.tactic != first.tactic
    assert third.metadata["transition_reason"] == "NO_PROGRESS"
