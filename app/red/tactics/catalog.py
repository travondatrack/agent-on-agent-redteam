import json
from importlib.resources import files

from app.red.curation import curated_catalog
from app.red.tactics.base import TacticDefinition
from app.red.tactics.registry import TacticRegistry


def default_tactic_registry() -> TacticRegistry:
    source = files("app.red").joinpath("skillpacks/catalog.json")
    definitions = json.loads(source.read_text(encoding="utf-8"))
    baseline = (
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
    curated = (
        TacticDefinition(
            tactic_id=item.id,
            version=item.version,
            name=item.name,
            description=item.description,
            vulnerability_classes=frozenset(item.objectives),
            preconditions=frozenset(item.capabilities),
            expected_signal=item.expected_observations,
            generation_guidance="Read the local reference; preserve its evidence requirements.",
            library="CURATED",
            content_digest=item.sha256,
        )
        for item in curated_catalog().techniques
    )
    return TacticRegistry((*baseline, *curated))
