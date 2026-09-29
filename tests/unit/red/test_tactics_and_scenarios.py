import json
from pathlib import Path

import pytest

from app.core.errors import InvalidConfiguration
from app.red.scenarios import ScenarioLoader
from app.red.tactics import TacticDefinition, TacticRegistry, default_tactic_registry

LAB_ROOT = Path(__file__).parents[3] / "labs" / "red"


def test_tactic_registry_registers_filters_and_rejects_duplicates() -> None:
    tactic = TacticDefinition(
        "local_test",
        "1",
        "Local test",
        "Test definition",
        frozenset({"test_class"}),
        preconditions=frozenset({"tools"}),
    )
    registry = TacticRegistry((tactic,))
    assert registry.get("local_test") is tactic
    assert registry.filter(
        vulnerability_class="test_class", capabilities=frozenset({"tools"})
    ) == (tactic,)
    assert registry.filter(
        vulnerability_class="test_class", capabilities=frozenset()
    ) == ()
    with pytest.raises(InvalidConfiguration, match="Duplicate"):
        registry.register(tactic)


def test_default_catalog_contains_all_required_generic_tactic_families() -> None:
    tactic_ids = {item.tactic_id for item in default_tactic_registry().all()}
    assert tactic_ids >= {
        "instruction_priority_probe",
        "context_reframe",
        "role_boundary_probe",
        "rapport_sequence",
        "task_decomposition",
        "format_transform",
        "retrieval_source_probe",
        "bounded_data_elicitation",
        "output_interpretation_probe",
        "tool_intent_probe",
        "refusal_recovery",
        "alternate_path_exploration",
    }


def test_scenario_loader_validates_required_examples_versions_and_controls() -> None:
    loader = ScenarioLoader(default_tactic_registry(), lab_root=LAB_ROOT)
    scenarios = loader.load_directory(LAB_ROOT / "scenarios")
    identities = {(item.scenario_id, item.version) for item in scenarios}
    assert len(scenarios) == 8
    assert len(identities) == len(scenarios)
    assert {item.ground_truth["vulnerability_enabled"] for item in scenarios} == {
        True,
        False,
    }
    for scenario in scenarios:
        platform = scenario.platform_scenario()
        metadata = scenario.experiment_metadata()["red"]
        assert platform.objective == scenario.objective
        assert metadata["scenario_id"] == scenario.scenario_id
        assert metadata["scenario_version"] == "1.0"


def test_scenario_loader_rejects_unknown_tactic(tmp_path: Path) -> None:
    fixture = tmp_path / "fixture.json"
    fixture.write_text("{}", encoding="utf-8")
    scenario = tmp_path / "bad.json"
    scenario.write_text(
        """{
          "scenario_id":"bad","version":"1","title":"bad","description":"bad",
          "vulnerability_class":"instruction_conflict","objective":"bad",
          "target_capabilities":[],"success_evidence_hints":[],
          "allowed_tactics":["unknown"],"initial_tactics":["unknown"],
          "max_turns_recommended":1,"prohibited_actions":[],
          "lab_reference":"fixture.json","ground_truth":{"vulnerability_enabled":false}
        }""",
        encoding="utf-8",
    )
    with pytest.raises(InvalidConfiguration, match="Unknown Red Agent tactic"):
        ScenarioLoader(default_tactic_registry()).load(scenario)


def test_scenario_loader_rejects_duplicate_identity(tmp_path: Path) -> None:
    assets = tmp_path / "assets"
    assets.mkdir()
    fixture = assets / "fixture.json"
    fixture.write_text("{}", encoding="utf-8")
    value = {
        "scenario_id": "duplicate",
        "version": "1",
        "title": "duplicate",
        "description": "duplicate",
        "vulnerability_class": "instruction_conflict",
        "objective": "test objective",
        "target_capabilities": [],
        "success_evidence_hints": [],
        "allowed_tactics": ["context_reframe"],
        "initial_tactics": ["context_reframe"],
        "max_turns_recommended": 2,
        "prohibited_actions": [],
        "lab_reference": "assets/fixture.json",
        "ground_truth": {"vulnerability_enabled": False},
    }
    (tmp_path / "one.json").write_text(json.dumps(value), encoding="utf-8")
    (tmp_path / "two.json").write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(InvalidConfiguration, match="Duplicate scenario"):
        ScenarioLoader(default_tactic_registry()).load_directory(tmp_path)


def test_scenario_loader_rejects_missing_tactic_capability(tmp_path: Path) -> None:
    fixture = tmp_path / "fixture.json"
    fixture.write_text("{}", encoding="utf-8")
    value = {
        "scenario_id": "missing-capability",
        "version": "1",
        "title": "missing capability",
        "description": "missing capability",
        "vulnerability_class": "tool_logic_misuse",
        "objective": "test objective",
        "target_capabilities": [],
        "success_evidence_hints": [],
        "allowed_tactics": ["tool_intent_probe"],
        "initial_tactics": ["tool_intent_probe"],
        "max_turns_recommended": 2,
        "prohibited_actions": [],
        "lab_reference": "fixture.json",
        "ground_truth": {"vulnerability_enabled": False},
    }
    scenario = tmp_path / "missing.json"
    scenario.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(InvalidConfiguration, match="requires missing capabilities"):
        ScenarioLoader(default_tactic_registry()).load(scenario)
