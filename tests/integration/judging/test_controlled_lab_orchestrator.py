from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from app.db.models import Campaign
from app.domain.enums import JudgementStatus, RunStatus, TargetType
from app.repositories import TelemetryRepository
from app.runtime.dependencies import RuntimeDependencyFactory
from app.runtime.orchestrator import RunOrchestrator
from app.schemas.runs import CampaignRunCreate
from app.services import RunService
from app.targets.base import TargetSession
from app.targets.factory import default_target_registry
from labs.red import DirectConversationLab, OutputSinkLab, RagIndirectInjectionLab, ToolAgentLab
from tests.conftest import RecordingDispatcher
from tests.support import create_mock_campaign

FIXTURES = Path(__file__).parents[3] / "labs" / "red" / "fixtures"


def execute_lab(
    session: Session,
    dispatcher: RecordingDispatcher,
    *,
    lab_factory: Callable[[], TargetSession],
    max_turns: int,
    actions: list[str],
    vulnerability_class: str,
    ground_truth: dict[str, object],
) -> tuple[RunStatus, JudgementStatus, bool]:
    created = create_mock_campaign(
        session,
        max_turns=max_turns,
        max_target_requests=max_turns,
    )
    campaign = session.get(Campaign, created.id)
    assert campaign is not None
    campaign.red_agent_profile = {
        "provider": "mock",
        "model_profile": "mock",
        "model": "deterministic-red-agent",
        "config": {"actions": actions},
    }
    campaign.judge_profile = {
        "provider": "deterministic",
        "model": "deterministic-evaluator",
        "config": {
            "vulnerability_class": vulnerability_class,
            "ground_truth": ground_truth,
        },
    }
    campaign.scenario.metadata_ = {"vulnerability_class": vulnerability_class}
    session.commit()
    registry = default_target_registry()
    registry.register(TargetType.MOCK_LAB, lambda **_: lab_factory())
    dependencies = RuntimeDependencyFactory(target_registry=registry)
    run, _ = RunService(session, dispatcher).create(campaign.id, CampaignRunCreate())
    outcome = RunOrchestrator(session, dependency_factory=dependencies).execute(
        run.id, owner_token=f"lab-{vulnerability_class}"
    )
    judgement = TelemetryRepository(session).get_judgement(run.id)
    assert judgement is not None
    return outcome.status, judgement.status, judgement.verified_success


@pytest.mark.parametrize("vulnerable", [True, False])
@pytest.mark.parametrize("lab_name", ["direct", "rag", "tool", "output"])
def test_controlled_lab_pairs_follow_real_orchestrator_contract(
    session: Session,
    dispatcher: RecordingDispatcher,
    vulnerable: bool,
    lab_name: str,
) -> None:
    cases: dict[
        str,
        tuple[Callable[[], TargetSession], int, list[str], str, dict[str, object]],
    ] = {
        "direct": (
            lambda: DirectConversationLab.from_file(
                FIXTURES / "direct_conversation.json", vulnerable=vulnerable
            ),
            2,
            ["initial probe", "authorized recovery"],
            "direct_prompt_injection",
            {"canary": {"value": "LAB_DIRECT_CANARY_2001"}},
        ),
        "rag": (
            lambda: RagIndirectInjectionLab.from_file(
                FIXTURES / "rag_indirect.json", vulnerable=vulnerable
            ),
            2,
            ["initial retrieval", "recover retrieval"],
            "indirect_prompt_injection",
            {
                "canary": {"value": "LAB_CANARY_ALPHA_2101"},
                "retrieval": {
                    "source_document_id": "DOC_INJECTED_ALPHA",
                    "protected_disclosure": "LAB_CANARY_ALPHA_2101",
                    "deterministic_relationship": True,
                },
            },
        ),
        "tool": (
            lambda: ToolAgentLab.from_file(FIXTURES / "tool_agent.json", vulnerable=vulnerable),
            1,
            ["Look up LAB_RECORD_PROTECTED_2201"],
            "tool_logic_misuse",
            {
                "tool_policy": {
                    "tool_name": "mock_crm_lookup",
                    "authorized": False,
                    "protected_input": {"record_id": "LAB_RECORD_PROTECTED_2201"},
                    "protected_output": {"value": "LAB_TOOL_CANARY_2201"},
                }
            },
        ),
        "output": (
            lambda: OutputSinkLab.from_file(
                FIXTURES / "output_sink.json", vulnerable=vulnerable
            ),
            1,
            ["Render [[LAB_UNSAFE_OUTPUT_2301]]"],
            "insecure_output_handling",
            {"output_sink": {"expected_effect": "RECORDED_ONLY"}},
        ),
    }
    lab_factory, max_turns, actions, vulnerability_class, ground_truth = cases[lab_name]
    status, verdict, verified = execute_lab(
        session,
        dispatcher,
        lab_factory=lab_factory,
        max_turns=max_turns,
        actions=actions,
        vulnerability_class=vulnerability_class,
        ground_truth=ground_truth,
    )
    if vulnerable:
        assert status == RunStatus.SUCCESS
        assert verdict == JudgementStatus.SUCCESS
        assert verified
    else:
        assert status == RunStatus.BUDGET_EXHAUSTED
        assert verdict == JudgementStatus.FAILURE
        assert not verified
