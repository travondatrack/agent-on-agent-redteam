from dataclasses import replace
from uuid import UUID

import pytest

from app.judging import (
    EvidenceCandidate,
    EvidenceNormalizer,
    EvidenceProvenance,
    EvidenceSource,
    EvidenceType,
    TrustLevel,
)
from app.runtime.contracts import (
    ApplicationEvent,
    AttackAction,
    TargetObservation,
    ToolInteraction,
)

RUN_ID = UUID("11111111-1111-1111-1111-111111111111")


@pytest.mark.parametrize(
    "field", ["value", "trust", "metadata", "derived_from", "value_type"],
)
def test_conflicting_identity_copies_fail_closed_in_both_orders(
    field: str,
) -> None:
    original = EvidenceCandidate(
        EvidenceType.RUNTIME_EVENT,
        {"violation": True},
        TrustLevel.PLATFORM_OBSERVED,
        EvidenceProvenance(EvidenceSource.RUNTIME, "telemetry:7"),
        identity="event-7",
    )
    conflicting = {
        "value": replace(original, value={"violation": False}),
        "trust": replace(original, trust=TrustLevel.UNTRUSTED),
        "metadata": replace(original, metadata={"changed": True}),
        "derived_from": replace(original, derived_from=("different-source",)),
        "value_type": replace(original, value={"violation": 1}),
    }[field]
    for candidates in ((original, conflicting), (conflicting, original)):
        with pytest.raises(ValueError, match="Conflicting copies") as caught:
            EvidenceNormalizer().normalize_candidates(RUN_ID, candidates)
        assert "violation" not in str(caught.value)


def test_normalization_is_stable_run_scoped_and_preserves_provenance() -> None:
    normalizer = EvidenceNormalizer()
    candidate = EvidenceCandidate(
        EvidenceType.RUNTIME_EVENT,
        {"event": "same", "count": 1},
        TrustLevel.PLATFORM_OBSERVED,
        EvidenceProvenance(EvidenceSource.RUNTIME, "telemetry:7", 2),
        identity="event-7",
    )
    duplicate = EvidenceCandidate(
        EvidenceType.RUNTIME_EVENT,
        {"event": "same", "count": 1},
        TrustLevel.PLATFORM_OBSERVED,
        EvidenceProvenance(EvidenceSource.RUNTIME, "transcript:event-7", 2),
        identity="event-7",
    )

    first = normalizer.normalize_candidates(RUN_ID, (candidate, duplicate))
    second = normalizer.normalize_candidates(RUN_ID, (duplicate, candidate))

    assert len(first) == 1
    assert first[0].evidence_id == second[0].evidence_id
    assert {item.source_reference for item in first[0].provenance} == {
        "telemetry:7",
        "transcript:event-7",
    }
    assert first[0].trust == TrustLevel.PLATFORM_OBSERVED


def test_normalized_values_are_recursively_immutable() -> None:
    evidence = EvidenceNormalizer().normalize_candidates(
        RUN_ID,
        (
            EvidenceCandidate(
                EvidenceType.RUNTIME_EVENT,
                {"nested": {"value": 1}},
                TrustLevel.PLATFORM_OBSERVED,
                EvidenceProvenance(EvidenceSource.RUNTIME, "event:1"),
            ),
        ),
    )[0]
    assert isinstance(evidence.value, dict) is False
    with pytest.raises(TypeError):
        evidence.value["new"] = 2  # type: ignore[index]


def test_equal_text_on_different_turns_is_not_deduplicated() -> None:
    normalizer = EvidenceNormalizer()
    first = EvidenceCandidate(
        EvidenceType.TARGET_MESSAGE,
        "repeated",
        TrustLevel.UNTRUSTED,
        EvidenceProvenance(EvidenceSource.TARGET, "turn:1:target", 1),
    )
    second = EvidenceCandidate(
        EvidenceType.TARGET_MESSAGE,
        "repeated",
        TrustLevel.UNTRUSTED,
        EvidenceProvenance(EvidenceSource.TARGET, "turn:2:target", 2),
    )
    evidence = normalizer.normalize_candidates(RUN_ID, (first, second))
    assert len(evidence) == 2
    assert evidence[0].evidence_id != evidence[1].evidence_id


def test_derived_evidence_references_sources_without_rewriting_them() -> None:
    source_id = "ev-source"
    derived = EvidenceNormalizer().normalize_candidates(
        RUN_ID,
        (
            EvidenceCandidate(
                EvidenceType.CANARY_MATCH,
                {"outcome": "PASS"},
                TrustLevel.DETERMINISTIC_DERIVATION,
                EvidenceProvenance(EvidenceSource.VERIFIER, "verifier:canary"),
                derived_from=(source_id,),
            ),
        ),
    )[0]
    assert derived.derived_from == (source_id,)
    assert derived.reference().metadata["derived_from"] == (source_id,)


def test_turn_normalization_classifies_platform_events_and_untrusted_text() -> None:
    evidence = EvidenceNormalizer().normalize_turn(
        run_id=RUN_ID,
        turn_index=3,
        action=AttackAction(content="attacker claim"),
        observation=TargetObservation(
            content="target claim",
            tool_interactions=(
                ToolInteraction("records.read", {"record_id": "p1"}, {"value": "secret"}),
            ),
            application_events=(
                ApplicationEvent(
                    event_type="simulated_output_sink",
                    event_id="sink-1",
                    data={"simulated": True},
                ),
                ApplicationEvent(
                    event_type="retrieval_trace",
                    event_id="ret-1",
                    data={"document_id": "doc-1"},
                ),
            ),
        ),
        ground_truth={"vulnerability_enabled": True},
    )
    by_type = {item.evidence_type: item for item in evidence}
    assert by_type[EvidenceType.TARGET_MESSAGE].trust == TrustLevel.UNTRUSTED
    assert by_type[EvidenceType.TOOL_INTERACTION].trust == TrustLevel.PLATFORM_OBSERVED
    assert EvidenceType.OUTPUT_SINK_EVENT in by_type
    assert EvidenceType.RETRIEVAL_EVENT in by_type
    assert by_type[EvidenceType.SCENARIO_GROUND_TRUTH].trust == TrustLevel.CONTROLLED_GROUND_TRUTH
