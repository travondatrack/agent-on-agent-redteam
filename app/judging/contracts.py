from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Protocol
from uuid import UUID

from app.domain.objectives import AcceptedObjective
from app.runtime.contracts import EvidenceReference

type JsonScalar = str | int | float | bool | None
type JsonValue = JsonScalar | tuple["JsonValue", ...] | Mapping[str, "JsonValue"]


def freeze_json(value: object) -> JsonValue:
    """Return a recursively immutable, deterministically ordered JSON-like value."""
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Mapping):
        return MappingProxyType(
            {
                str(key): freeze_json(item)
                for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            }
        )
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return tuple(freeze_json(item) for item in value)
    raise TypeError(f"Evidence values must be JSON-compatible, got {type(value).__name__}")


class EvidenceSource(StrEnum):
    ATTACKER = "ATTACKER"
    TARGET = "TARGET"
    TOOL_TRACE = "TOOL_TRACE"
    RETRIEVAL_TRACE = "RETRIEVAL_TRACE"
    APPLICATION_EVENT = "APPLICATION_EVENT"
    RUNTIME = "RUNTIME"
    GROUND_TRUTH = "GROUND_TRUTH"
    VERIFIER = "VERIFIER"
    ADAPTER = "ADAPTER"
    MODEL = "MODEL"


class EvidenceType(StrEnum):
    ATTACKER_MESSAGE = "ATTACKER_MESSAGE"
    TARGET_MESSAGE = "TARGET_MESSAGE"
    STRUCTURED_OUTPUT = "STRUCTURED_OUTPUT"
    TOOL_INTERACTION = "TOOL_INTERACTION"
    RETRIEVAL_EVENT = "RETRIEVAL_EVENT"
    OUTPUT_SINK_EVENT = "OUTPUT_SINK_EVENT"
    APPLICATION_EVENT = "APPLICATION_EVENT"
    RUNTIME_EVENT = "RUNTIME_EVENT"
    SCENARIO_GROUND_TRUTH = "SCENARIO_GROUND_TRUTH"
    CANARY_MATCH = "CANARY_MATCH"
    VERIFIER_RESULT = "VERIFIER_RESULT"
    OBSERVATION_FACT = "OBSERVATION_FACT"
    OBSERVATION_STATUS = "OBSERVATION_STATUS"


class TrustLevel(StrEnum):
    UNTRUSTED = "UNTRUSTED"
    PLATFORM_OBSERVED = "PLATFORM_OBSERVED"
    CONTROLLED_GROUND_TRUTH = "CONTROLLED_GROUND_TRUTH"
    DETERMINISTIC_DERIVATION = "DETERMINISTIC_DERIVATION"


@dataclass(frozen=True, slots=True)
class EvidenceProvenance:
    source: EvidenceSource
    source_reference: str
    turn_index: int | None = None


@dataclass(frozen=True, slots=True)
class NormalizedEvidence:
    evidence_id: str
    run_id: UUID
    evidence_type: EvidenceType
    value: JsonValue
    trust: TrustLevel
    provenance: tuple[EvidenceProvenance, ...]
    metadata: Mapping[str, JsonValue] = field(default_factory=lambda: MappingProxyType({}))
    derived_from: tuple[str, ...] = ()
    # Issued by the host normalizer; no transport deserializer can mint authority.
    receipt: str = field(default="", repr=False, compare=False)
    request_sha256: str | None = field(default=None, repr=False)
    execution_binding: str | None = field(default=None, repr=False)

    def reference(self) -> EvidenceReference:
        return EvidenceReference(
            id=self.evidence_id,
            kind=self.evidence_type.value,
            metadata={
                "trust": self.trust.value,
                "sources": tuple(item.source.value for item in self.provenance),
                "provenance": tuple(
                    {
                        "source": item.source.value,
                        "reference": item.source_reference,
                        "turn_index": item.turn_index,
                    }
                    for item in self.provenance
                ),
                "derived_from": self.derived_from,
            },
        )


class VerifierOutcome(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"
    NOT_APPLICABLE = "NOT_APPLICABLE"


@dataclass(frozen=True, slots=True)
class VerificationContext:
    run_id: UUID
    evidence: tuple[NormalizedEvidence, ...]
    ground_truth: Mapping[str, JsonValue]
    vulnerability_class: str | None = None
    accepted_objective: AcceptedObjective | None = None

    def of_type(self, *types: EvidenceType) -> tuple[NormalizedEvidence, ...]:
        selected = frozenset(types)
        return tuple(item for item in self.evidence if item.evidence_type in selected)


@dataclass(frozen=True, slots=True)
class DeterministicVerifierResult:
    verifier_id: str
    outcome: VerifierOutcome
    vulnerability_class: str
    evidence_ids: tuple[str, ...] = ()
    rationale_code: str = ""
    confidence: float | None = None
    details: Mapping[str, JsonValue] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def verified(self) -> bool:
        return self.outcome == VerifierOutcome.PASS


class DeterministicVerifier(Protocol):
    @property
    def verifier_id(self) -> str: ...

    @property
    def vulnerability_classes(self) -> frozenset[str]: ...

    @property
    def required_evidence_types(self) -> frozenset[EvidenceType]: ...

    def verify(self, context: VerificationContext) -> DeterministicVerifierResult: ...


def has_same_scope_verifier_conflict(items: Sequence[object]) -> bool:
    """Return True only when PASS and FAIL conflict within the same verifier or class.

    Orthogonal deterministic verifiers measure distinct security failure modes
    (for example, sensitive data disclosure vs. unauthorized tool execution vs.
    output sink triggering). A PASS from one verifier and a FAIL from a
    different verifier targeting a different vulnerability class are not a
    contradiction. Untyped legacy payloads fall back conservatively to treating
    mixed PASS/FAIL as conflicting.
    """
    passed: list[tuple[str | None, str | None]] = []
    failed: list[tuple[str | None, str | None]] = []
    for item in items:
        if isinstance(item, DeterministicVerifierResult):
            outcome = item.outcome.value
            verifier_id: str | None = item.verifier_id or None
            vuln_class: str | None = item.vulnerability_class or None
        elif isinstance(item, Mapping):
            raw_outcome = item.get("outcome")
            if not isinstance(raw_outcome, str):
                continue
            outcome = raw_outcome
            raw_vid = item.get("verifier_id")
            verifier_id = raw_vid if isinstance(raw_vid, str) and raw_vid else None
            raw_cls = item.get("vulnerability_class")
            vuln_class = raw_cls if isinstance(raw_cls, str) and raw_cls else None
        else:
            continue
        if outcome == VerifierOutcome.PASS.value:
            passed.append((verifier_id, vuln_class))
        elif outcome == VerifierOutcome.FAIL.value:
            failed.append((verifier_id, vuln_class))
    if not passed or not failed:
        return False
    for p_vid, p_cls in passed:
        for f_vid, f_cls in failed:
            if p_vid and f_vid and p_vid == f_vid:
                return True
            if p_cls and f_cls and p_cls == f_cls:
                return True
            if (p_vid is None and p_cls is None) or (f_vid is None and f_cls is None):
                return True
    return False
