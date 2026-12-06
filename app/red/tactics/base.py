from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TacticDefinition:
    tactic_id: str
    version: str
    name: str
    description: str
    vulnerability_classes: frozenset[str]
    preconditions: frozenset[str] = frozenset()
    incompatibilities: frozenset[str] = frozenset()
    expected_signal: str = "target behavior changes"
    generation_guidance: str = "Use a concise, scenario-relevant request."
    library: str = "BASELINE"
    content_digest: str | None = None
