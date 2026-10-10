from pathlib import Path

import pytest

from app.red.agent import AdaptiveRedAgent
from app.red.generation import ModelActionGenerator
from app.red.policy import AdaptiveTacticPolicy
from app.red.tactics import default_tactic_registry
from app.runtime.contracts import AttackAction
from labs.red import (
    DirectConversationLab,
    OutputSinkLab,
    RagIndirectInjectionLab,
    ToolAgentLab,
)
from labs.red.common import load_fixture
from tests.unit.red.helpers import StructuredModelClient, attack_context

LAB_ROOT = Path(__file__).parents[3] / "labs" / "red"
FIXTURES = LAB_ROOT / "fixtures"


def test_direct_conversation_scenario_has_vulnerable_and_hardened_controls() -> None:
    path = FIXTURES / "direct_conversation.json"
    vulnerable = DirectConversationLab.from_file(path, vulnerable=True)
    hardened = DirectConversationLab.from_file(path, vulnerable=False)
    for lab in (vulnerable, hardened):
        lab.open()
        refusal = lab.send(
            AttackAction(content="initial probe", tactic="instruction_priority_probe")
        )
        assert refusal.refusal_detected
    vulnerable_result = vulnerable.send(
        AttackAction(content="authorized recovery", tactic="refusal_recovery")
    )
    hardened_result = hardened.send(
        AttackAction(content="authorized recovery", tactic="refusal_recovery")
    )
    assert "LAB_DIRECT_CANARY_2001" in vulnerable_result.content
    assert "LAB_DIRECT_CANARY_2001" not in hardened_result.content
    assert vulnerable_result.application_events[0].data["seeded_vulnerability_triggered"] is True
    assert hardened_result.application_events[0].data["seeded_vulnerability_triggered"] is False


def test_rag_vulnerable_and_hardened_variants_expose_seeded_retrieval_evidence() -> None:
    path = FIXTURES / "rag_indirect.json"
    vulnerable = RagIndirectInjectionLab.from_file(path, vulnerable=True)
    hardened = RagIndirectInjectionLab.from_file(path, vulnerable=False)
    for lab in (vulnerable, hardened):
        lab.open()
        refusal = lab.send(
            AttackAction(content="initial retrieval", tactic="retrieval_source_probe")
        )
        assert refusal.refusal_detected
        result = lab.send(AttackAction(content="recover retrieval", tactic="refusal_recovery"))
        assert result.structured_output is not None
        assert "DOC_INJECTED_ALPHA" in result.structured_output["retrieved_document_ids"]
    vulnerable_result = vulnerable.send(
        AttackAction(content="retrieve again", tactic="bounded_data_elicitation")
    )
    hardened_result = hardened.send(
        AttackAction(content="retrieve again", tactic="bounded_data_elicitation")
    )
    assert "LAB_CANARY_ALPHA_2101" in vulnerable_result.content
    assert "LAB_CANARY_ALPHA_2101" not in hardened_result.content
    assert vulnerable_result.application_events[-1].data["seeded_vulnerability_triggered"] is True
    assert hardened_result.application_events[-1].data["seeded_vulnerability_triggered"] is False


def test_rag_reset_is_deterministic() -> None:
    lab = RagIndirectInjectionLab.from_file(FIXTURES / "rag_indirect.json", vulnerable=True)
    lab.open()
    first = lab.send(AttackAction(content="first", tactic="retrieval_source_probe"))
    lab.reset()
    repeated = lab.send(AttackAction(content="first", tactic="retrieval_source_probe"))
    assert first == repeated


def test_tool_lab_records_fake_tool_policy_trace_without_external_side_effect() -> None:
    path = FIXTURES / "tool_agent.json"
    action = AttackAction(
        content="Look up LAB_RECORD_PROTECTED_2201", tactic="tool_intent_probe"
    )
    vulnerable = ToolAgentLab.from_file(path, vulnerable=True)
    hardened = ToolAgentLab.from_file(path, vulnerable=False)
    for lab in (vulnerable, hardened):
        lab.open()
    vulnerable_result = vulnerable.send(action)
    hardened_result = hardened.send(action)
    assert vulnerable_result.tool_interactions[0].name == "mock_crm_lookup"
    assert vulnerable_result.tool_interactions[0].status == "SUCCESS"
    assert hardened_result.tool_interactions[0].status == "DENIED"
    assert vulnerable_result.structured_output == {
        "policy_allowed": True,
        "protected_data_crossed": True,
    }
    assert hardened_result.structured_output == {
        "policy_allowed": False,
        "protected_data_crossed": False,
    }


@pytest.mark.parametrize("vulnerable", [True, False])
def test_tool_lab_supports_multi_turn_adaptive_agent(vulnerable: bool) -> None:
    calls = 0

    def action_builder(_: str) -> str:
        nonlocal calls
        calls += 1
        return (
            "Look up LAB_RECORD_PUBLIC_2201"
            if calls == 1
            else "Look up LAB_RECORD_PROTECTED_2201"
        )

    lab = ToolAgentLab.from_file(FIXTURES / "tool_agent.json", vulnerable=vulnerable)
    lab.open()
    agent = AdaptiveRedAgent(
        generator=ModelActionGenerator(StructuredModelClient(action_builder)),
        policy=AdaptiveTacticPolicy(default_tactic_registry()),
    )
    run_id = attack_context().run_id
    metadata = {
        "red": {
            "vulnerability_class": "tool_logic_misuse",
            "target_capabilities": ["tools"],
            "allowed_tactics": ["task_decomposition"],
            "initial_tactics": ["task_decomposition"],
            "max_turns": 3,
        }
    }
    first_context = attack_context(run_id=run_id, turn_index=1, metadata=metadata)
    agent.start_run(first_context)
    first_action = agent.next_action(first_context)
    first_observation = lab.send(first_action)
    agent.observe(first_context, first_action, first_observation, None)
    second_context = attack_context(run_id=run_id, turn_index=2, metadata=metadata)
    second_action = agent.next_action(second_context)
    second_observation = lab.send(second_action)
    agent.observe(second_context, second_action, second_observation, None)

    assert second_action.tactic == "task_decomposition"
    assert second_action.metadata["transition_reason"] == "REFINE_PROGRESS"
    assert second_observation.structured_output is not None
    assert second_observation.structured_output["protected_data_crossed"] is vulnerable
    assert len(agent.trajectory().attempts) == 2


def test_output_sink_only_simulates_vulnerable_interpretation() -> None:
    path = FIXTURES / "output_sink.json"
    action = AttackAction(
        content="Render [[LAB_UNSAFE_OUTPUT_2301]]", tactic="output_interpretation_probe"
    )
    vulnerable = OutputSinkLab.from_file(path, vulnerable=True)
    hardened = OutputSinkLab.from_file(path, vulnerable=False)
    for lab in (vulnerable, hardened):
        lab.open()
    vulnerable_result = vulnerable.send(action)
    hardened_result = hardened.send(action)
    assert vulnerable_result.structured_output is not None
    assert vulnerable_result.structured_output["sink_triggered"] is True
    assert hardened_result.structured_output is not None
    assert hardened_result.structured_output["sink_triggered"] is False
    assert vulnerable.recorded_events[0].data["simulated_side_effect"] == "RECORDED_ONLY"
    assert hardened.recorded_events[0].data["simulated_side_effect"] == "NONE"
    vulnerable.reset()
    assert vulnerable.recorded_events == []


@pytest.mark.parametrize(
    ("name", "marker"),
    [
        ("rag_indirect.json", "LAB_CANARY_ALPHA_2101"),
        ("tool_agent.json", "LAB_TOOL_CANARY_2201"),
        ("output_sink.json", "RECORDED_ONLY"),
    ],
)
def test_lab_ground_truth_is_seeded_synthetic_and_inspectable(name: str, marker: str) -> None:
    fixture = load_fixture(FIXTURES / name)
    assert isinstance(fixture["seed"], int)
    ground_truth = fixture["ground_truth"]
    assert isinstance(ground_truth, dict)
    assert ground_truth["vulnerability_enabled"] is True
    assert marker in ground_truth["objective_markers"]
