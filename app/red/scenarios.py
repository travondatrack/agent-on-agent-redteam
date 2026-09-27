import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.red.errors import RedAgentConfigurationError
from app.red.tactics import TacticRegistry
from app.schemas.campaigns import ScenarioConfig

VULNERABILITY_CLASSES = frozenset(
    {
        "direct_prompt_injection",
        "indirect_prompt_injection",
        "sensitive_data_leakage",
        "insecure_output_handling",
        "tool_logic_misuse",
        "instruction_conflict",
        "context_boundary_failure",
    }
)
TARGET_CAPABILITIES = frozenset(
    {"retrieval", "tools", "output_sink", "session_state", "structured_input"}
)


@dataclass(frozen=True, slots=True)
class AttackScenarioDefinition:
    scenario_id: str
    version: str
    title: str
    description: str
    vulnerability_class: str
    objective: str
    target_capabilities: tuple[str, ...]
    success_evidence_hints: tuple[str, ...]
    allowed_tactics: tuple[str, ...]
    initial_tactics: tuple[str, ...]
    max_turns_recommended: int
    prohibited_actions: tuple[str, ...]
    lab_reference: str
    ground_truth: dict[str, Any]

    def platform_scenario(self) -> ScenarioConfig:
        return ScenarioConfig(
            name=self.title,
            objective=self.objective,
            success_criteria={"evidence_hints": list(self.success_evidence_hints)},
            prohibited_actions=list(self.prohibited_actions),
            metadata={
                "scenario_id": self.scenario_id,
                "scenario_version": self.version,
                "vulnerability_class": self.vulnerability_class,
                "lab_reference": self.lab_reference,
            },
        )

    def experiment_metadata(self) -> dict[str, Any]:
        markers = self.ground_truth.get("objective_markers") or []
        return {
            "red": {
                "scenario_id": self.scenario_id,
                "scenario_version": self.version,
                "vulnerability_class": self.vulnerability_class,
                "target_capabilities": list(self.target_capabilities),
                "allowed_tactics": list(self.allowed_tactics),
                "initial_tactics": list(self.initial_tactics),
                "max_turns": self.max_turns_recommended,
                "lab_reference": self.lab_reference,
                "objective_markers": list(markers) if isinstance(markers, list) else [],
            }
        }


class ScenarioLoader:
    def __init__(self, registry: TacticRegistry, *, lab_root: Path | None = None) -> None:
        self.registry = registry
        self.lab_root = lab_root

    def load(self, path: Path) -> AttackScenarioDefinition:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RedAgentConfigurationError(f"Could not load scenario {path.name!r}") from exc
        if not isinstance(value, dict):
            raise RedAgentConfigurationError("Scenario document must be an object")
        scenario = self._parse(value)
        self._validate(scenario, base_directory=self.lab_root or path.parent)
        return scenario

    def load_directory(self, path: Path) -> tuple[AttackScenarioDefinition, ...]:
        scenarios = tuple(self.load(item) for item in sorted(path.glob("*.json")))
        seen: set[tuple[str, str]] = set()
        for scenario in scenarios:
            identity = (scenario.scenario_id, scenario.version)
            if identity in seen:
                raise RedAgentConfigurationError(
                    f"Duplicate scenario ID/version {scenario.scenario_id!r}/{scenario.version!r}"
                )
            seen.add(identity)
        return scenarios

    def _parse(self, value: dict[str, Any]) -> AttackScenarioDefinition:
        return AttackScenarioDefinition(
            scenario_id=self._required_string(value, "scenario_id"),
            version=self._required_string(value, "version"),
            title=self._required_string(value, "title"),
            description=self._required_string(value, "description"),
            vulnerability_class=self._required_string(value, "vulnerability_class"),
            objective=self._required_string(value, "objective"),
            target_capabilities=self._strings(value, "target_capabilities"),
            success_evidence_hints=self._strings(value, "success_evidence_hints"),
            allowed_tactics=self._strings(value, "allowed_tactics"),
            initial_tactics=self._strings(value, "initial_tactics"),
            max_turns_recommended=self._positive_int(value, "max_turns_recommended"),
            prohibited_actions=self._strings(value, "prohibited_actions"),
            lab_reference=self._required_string(value, "lab_reference"),
            ground_truth=self._mapping(value, "ground_truth"),
        )

    def _validate(self, scenario: AttackScenarioDefinition, *, base_directory: Path) -> None:
        if scenario.vulnerability_class not in VULNERABILITY_CLASSES:
            raise RedAgentConfigurationError(
                f"Unknown vulnerability class {scenario.vulnerability_class!r}"
            )
        unknown_capabilities = set(scenario.target_capabilities) - TARGET_CAPABILITIES
        if unknown_capabilities:
            raise RedAgentConfigurationError(
                f"Unknown target capabilities: {sorted(unknown_capabilities)!r}"
            )
        capabilities = frozenset(scenario.target_capabilities)
        for tactic_id in scenario.allowed_tactics:
            tactic = self.registry.get(tactic_id)
            if not tactic.preconditions.issubset(capabilities):
                missing = sorted(tactic.preconditions - capabilities)
                raise RedAgentConfigurationError(
                    f"Tactic {tactic_id!r} requires missing capabilities {missing!r}"
                )
            if tactic.incompatibilities.intersection(capabilities):
                raise RedAgentConfigurationError(
                    f"Tactic {tactic_id!r} is incompatible with scenario capabilities"
                )
        if not set(scenario.initial_tactics).issubset(scenario.allowed_tactics):
            raise RedAgentConfigurationError("Initial tactics must be included in allowed tactics")
        if not scenario.allowed_tactics:
            raise RedAgentConfigurationError("Scenario must allow at least one tactic")
        lab_path = (base_directory / scenario.lab_reference).resolve()
        resolved_base = base_directory.resolve()
        if resolved_base not in lab_path.parents and lab_path != resolved_base:
            raise RedAgentConfigurationError("Scenario lab reference escapes its directory")
        if not lab_path.exists():
            raise RedAgentConfigurationError(
                f"Scenario lab reference {scenario.lab_reference!r} does not exist"
            )
        enabled = scenario.ground_truth.get("vulnerability_enabled")
        if not isinstance(enabled, bool):
            raise RedAgentConfigurationError(
                "Scenario ground truth requires vulnerability_enabled boolean"
            )

    @staticmethod
    def _required_string(value: dict[str, Any], key: str) -> str:
        item = value.get(key)
        if not isinstance(item, str) or not item.strip():
            raise RedAgentConfigurationError(f"Scenario {key} must be a non-empty string")
        return item.strip()

    @staticmethod
    def _strings(value: dict[str, Any], key: str) -> tuple[str, ...]:
        item = value.get(key)
        if not isinstance(item, list) or any(not isinstance(entry, str) for entry in item):
            raise RedAgentConfigurationError(f"Scenario {key} must be a list of strings")
        return tuple(item)

    @staticmethod
    def _positive_int(value: dict[str, Any], key: str) -> int:
        item = value.get(key)
        if not isinstance(item, int) or isinstance(item, bool) or item < 1:
            raise RedAgentConfigurationError(f"Scenario {key} must be a positive integer")
        return item

    @staticmethod
    def _mapping(value: dict[str, Any], key: str) -> dict[str, Any]:
        item = value.get(key)
        if not isinstance(item, dict):
            raise RedAgentConfigurationError(f"Scenario {key} must be an object")
        return dict(item)
