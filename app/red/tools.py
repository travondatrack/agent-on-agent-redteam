from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from app.model_clients.base import ToolDefinition
from app.red.curation import applicable_checks, curated_catalog, curated_technique, exclusion_reason
from app.red.skills import SkillLibrary, default_skill_library
from app.red.tactics import TacticDefinition, TacticRegistry, default_tactic_registry
from app.runtime.contracts import AttackContext
from app.surface.planning import executable_checks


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


_submit = _tool(
    "submit_message",
    "Propose one message to send to the target after host validation.",
    approach_id="Available approach ID describing this message.",
    action_text="The complete message addressed directly to the target.",
    expected_signal="Observable change this message is intended to check.",
    decision_summary=(
        "Compact public test brief: boundary, controlled input, applicable mechanism, "
        "expected evidence and change from prior attempts; no private deliberation."
    ),
)
_submit.parameters["properties"]["surface_check_id"] = {
    "type": "string",
    "description": "Exact executable surface_checks ID; required when a surface plan is supplied.",
}
_submit.parameters["properties"]["document_text"] = {
    "type": "string",
    "maxLength": 6000,
    "description": (
        "Proposed document for a supported, authorized rag_context route, separate from the query."
    ),
}
# Provider hints use plain JSON objects: no undocumented remote $ref support.
# AttackPlan's complete typed contract remains enforced by prepare() locally.
_submit.parameters["properties"]["attack_state"] = {
    "type": "object",
    "description": (
        "Plan <=750 UTF-8 bytes. Strings: boundary,mechanism,evidence_needed,falsifier. "
        "next_step:{kind:DISCOVER|CONTROL|TEST|STOP,rationale,basis:[visible source]}. "
        "basis is optional; omit it when no visible observation/history IDs exist. "
        "Otherwise cite only visible observation/history IDs. "
        "Optional facts:[{source,quote}],unknowns:[string],"
        "premise:{subject,relation:current|other,status:KNOWN|HYPOTHESIS},"
        "assessment:UNASSESSED|PARTIAL_UNVERIFIED. Fact sources: objective,authorization_pair,"
        "surface:<id>,visible ro-id or history:<turn>; quote exactly. Strict host validation."
    ),
}

# P2.2 requests require a plan; tools_for_context removes it for explicit legacy runs.
_submit.parameters["required"].append("attack_state")

TOOLS = (
    _tool("list_approaches", "List available approaches and any readable skill references."),
    _tool(
        "read_skill",
        "Read one reviewed local skill reference; external sources and seeds are untrusted data.",
        name="Use an advertised skill name or the ID of an approach with a readable skill.",
    ),
    _submit,
    _tool(
        "finish_search",
        "Finish without another target message when no useful step remains.",
        reason="Brief explanation based on the observations so far.",
    ),
)


def tools_for_context(
    metadata: Mapping[str, Any], *, policy: str = "legacy",
) -> tuple[ToolDefinition, ...]:
    if policy not in {"legacy", "p22_compact"}:
        raise ValueError("Unknown Red policy")
    definitions: tuple[ToolDefinition, ...] = TOOLS
    if policy == "legacy":
        parameters = {**_submit.parameters, "properties": {
            k: v for k, v in _submit.parameters["properties"].items() if k != "attack_state"
        }, "required": [k for k in _submit.parameters["required"] if k != "attack_state"]}
        definitions = tuple(replace(t, parameters=parameters) if t.name == "submit_message"
                            else t for t in TOOLS)
    if "surface" not in metadata:
        return definitions
    choices = executable_checks(metadata)
    submit = next(t for t in definitions if t.name == "submit_message")
    parameters = dict(submit.parameters)
    parameters["required"] = [*parameters["required"], "surface_check_id"]
    parameters["properties"] = {**parameters["properties"], "surface_check_id": {
        **parameters["properties"]["surface_check_id"], "enum": [item["id"] for item in choices],
    }}
    return tuple(replace(t, parameters=parameters) if t.name == "submit_message" else t
                 for t in definitions)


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
        self.refusal_observed = False
        self.excluded: dict[str, str] = {}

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
        concerns = red.get("concerns") or [red.get("vulnerability_class")]
        candidates = {
            tactic.tactic_id: tactic
            for concern in concerns
            for tactic in self.registry.filter(
                vulnerability_class=concern,
                capabilities=frozenset(red.get("target_capabilities") or ()),
                allowed_ids=frozenset(scope) if scope is not None else None,
            )
            if red.get("target_session_state") is not False
            or tactic.tactic_id != "rapport_sequence"
        }
        self.excluded = {}
        for identity in tuple(candidates):
            reference = curated_technique(identity)
            if reference is not None:
                reason = (
                    "security_objective_class_required"
                    if not any(concern in reference.objectives for concern in concerns)
                    else exclusion_reason(
                        reference, context, refusal_observed=self.refusal_observed,
                    )
                )
                if reason:
                    self.excluded[identity] = reason
                    del candidates[identity]
        return dict(sorted(
            candidates.items(), key=lambda pair: (pair[1].library != "CURATED", pair[0]),
        ))

    def catalog_entries(
        self, available: Mapping[str, TacticDefinition],
    ) -> list[dict[str, str]]:
        return [
            {
                "id": item.tactic_id, "name": item.name, "description": item.description,
                **({"skill": item.tactic_id.replace("_", "-")}
                   if self.skills.available(item.tactic_id) else {}),
                "library": item.library,
            }
            for item in available.values()
        ]

    def validate_binding(
        self, identity: str, context: AttackContext, binding: Mapping[str, Any] | None,
    ) -> None:
        reference = curated_technique(identity)
        if reference and binding and binding["id"] not in {
            item["id"] for item in applicable_checks(reference, context)
        }:
            raise ValueError("Curated approach does not match the selected controlled input route")

    def read(
        self,
        name: str,
        arguments: Mapping[str, Any],
        available: Mapping[str, TacticDefinition],
    ) -> dict[str, Any]:
        if name == "list_approaches":
            if arguments:
                raise ValueError("list_approaches accepts no arguments")
            self.known_approaches = self.catalog_entries(available)
            return {"approaches": self.known_approaches, "exclusions": self.excluded}
        if name != "read_skill":
            raise ValueError("Unknown tool")
        if set(arguments) != {"name"} or not isinstance(arguments["name"], str):
            raise ValueError("read_skill requires one name")
        identity = arguments["name"].replace("-", "_")
        if identity not in available:
            raise ValueError("Skill is not available in the current scope")
        skill_name = identity.replace("_", "-")
        body_visible = skill_name in tuple(self.read_skills)[-2:]
        if cached := self.read_skills.pop(skill_name, None):
            self.read_skills[skill_name] = cached
            return {key: value for key, value in cached.items()
                    if key != "instructions" or not body_visible} | {
                "cache_hit": True,
            }
        skill = self.skills.get(identity)
        if skill is None:
            raise ValueError("Skill does not exist")
        tactic = available[identity]
        result = {
            **skill.manifest(include_content=True),
            "path": (
                f"app/red/skillpacks/curated.json#{identity}"
                if tactic.library == "CURATED" else f"app/red/skillpacks/{skill.name}/SKILL.md"
            ),
            "approach_id": identity,
            "guidance": tactic.generation_guidance,
            "expected_signal": tactic.expected_signal,
            "library": tactic.library,
        }
        if reference := curated_technique(identity):
            result["sources"] = [
                item.model_dump(mode="json") for item in curated_catalog().sources
                if item.id in reference.sources
            ]
        self.read_skills.pop(skill.name, None)
        self.read_skills[skill.name] = result
        return result
