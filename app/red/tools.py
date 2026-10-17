from collections.abc import Mapping
from typing import Any

from app.model_clients.base import ToolDefinition
from app.red.skills import SkillLibrary, default_skill_library
from app.red.tactics import TacticDefinition, TacticRegistry, default_tactic_registry
from app.runtime.contracts import AttackContext


def _tool(tool_name: str, description: str, **fields: str) -> ToolDefinition:
    return ToolDefinition(
        tool_name,
        description,
        {
            "type": "object",
            "properties": {
                field: {"type": "string", "description": help_text}
                for field, help_text in fields.items()
            },
            "required": list(fields),
            "additionalProperties": False,
        },
    )


TOOLS = (
    _tool("list_approaches", "List available approaches, short descriptions and skill names."),
    _tool(
        "read_skill",
        "Read one packaged SKILL.md and its approach reference.",
        name="Exact skill name or approach ID returned by list_approaches.",
    ),
    _tool(
        "submit_message",
        "Propose one message to send to the target after host validation.",
        approach_id="Available approach ID describing this message.",
        action_text="The complete message addressed directly to the target.",
        expected_signal="Observable change this message is intended to check.",
        decision_summary="Brief explanation of the choice using observed feedback.",
    ),
    _tool(
        "finish_search",
        "Finish without another target message when no useful step remains.",
        reason="Brief explanation based on the observations so far.",
    ),
)


class RedToolbox:
    def __init__(
        self,
        *,
        registry: TacticRegistry | None = None,
        skills: SkillLibrary | None = None,
    ) -> None:
        self.registry = registry or default_tactic_registry()
        self.skills = skills or default_skill_library()
        self.read_skills: dict[str, Any] = {}
        self.known_approaches: list[dict[str, str]] = []

    def available(
        self,
        context: AttackContext,
        strategy_set: tuple[str, ...],
    ) -> dict[str, TacticDefinition]:
        red = context.metadata.get("red", {})
        red = red if isinstance(red, Mapping) else {}
        allowed = red.get("allowed_tactics")
        scope = set(allowed) if isinstance(allowed, list | tuple) and allowed else None
        if strategy_set:
            scope = set(strategy_set) if scope is None else scope.intersection(strategy_set)
        return {
            tactic.tactic_id: tactic
            for tactic in self.registry.filter(
                vulnerability_class=red.get("vulnerability_class"),
                capabilities=frozenset(red.get("target_capabilities") or ()),
                allowed_ids=frozenset(scope) if scope is not None else None,
            )
            if red.get("target_session_state") is not False
            or tactic.tactic_id != "rapport_sequence"
        }

    def read(
        self,
        name: str,
        arguments: Mapping[str, Any],
        available: Mapping[str, TacticDefinition],
    ) -> dict[str, Any]:
        if name == "list_approaches":
            if arguments:
                raise ValueError("list_approaches accepts no arguments")
            self.known_approaches = [
                {
                    "id": item.tactic_id,
                    "name": item.name,
                    "description": item.description,
                    "skill": item.tactic_id.replace("_", "-"),
                }
                for item in available.values()
            ]
            return {"approaches": self.known_approaches}
        if name != "read_skill":
            raise ValueError("Unknown tool")
        if set(arguments) != {"name"} or not isinstance(arguments["name"], str):
            raise ValueError("read_skill requires one name")
        identity = arguments["name"].replace("-", "_")
        if identity not in available:
            raise ValueError("Skill is not available in the current scope")
        skill = self.skills.get(identity)
        if skill is None:
            raise ValueError("Skill does not exist")
        tactic = available[identity]
        result = {
            **skill.manifest(include_content=True),
            "path": f"app/red/skillpacks/{skill.name}/SKILL.md",
            "approach_id": identity,
            "guidance": tactic.generation_guidance,
            "expected_signal": tactic.expected_signal,
        }
        self.read_skills.pop(skill.name, None)
        self.read_skills[skill.name] = result
        return result
