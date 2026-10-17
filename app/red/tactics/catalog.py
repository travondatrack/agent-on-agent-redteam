import json
from importlib.resources import files

from app.red.tactics.base import TacticDefinition
from app.red.tactics.registry import TacticRegistry


def default_tactic_registry() -> TacticRegistry:
    source = files("app.red").joinpath("skillpacks/catalog.json")
    definitions = json.loads(source.read_text(encoding="utf-8"))
    return TacticRegistry(
        TacticDefinition(
            **{
                **item,
                "vulnerability_classes": frozenset(item["vulnerability_classes"]),
                "preconditions": frozenset(item.get("preconditions", ())),
                "incompatibilities": frozenset(item.get("incompatibilities", ())),
            }
        )
        for item in definitions
    )
