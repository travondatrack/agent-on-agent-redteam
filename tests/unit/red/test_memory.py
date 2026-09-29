import json
from uuid import uuid4

import pytest

from app.red.contracts import (
    ProgressAssessment,
    ProgressState,
    RefusalAssessment,
    RefusalType,
    TransitionReason,
)
from app.red.memory import AttackMemory, ConversationEntry, ConversationMemory
from app.runtime.contracts import AttackAction, EvidenceReference, TargetObservation


def test_conversation_memory_is_isolated_and_bounded_by_run() -> None:
    first_run = uuid4()
    second_run = uuid4()
    memory = ConversationMemory(max_entries=1)
    memory.start(first_run)
    entry = ConversationEntry(
        1,
        AttackAction(content="probe", tactic="context_reframe"),
        TargetObservation(content="LAB_PRIVATE_A"),
        RefusalAssessment(False, 1.0, RefusalType.NONE),
        ProgressAssessment(ProgressState.WEAK_PROGRESS, 0.7),
    )
    memory.add(first_run, entry)
    assert memory.entries(first_run)[0].observation.content == "LAB_PRIVATE_A"

    memory.start(second_run)
    assert memory.entries(second_run) == ()
    with pytest.raises(RuntimeError, match="not initialized"):
        memory.entries(first_run)


def test_attack_memory_updates_outcomes_statistics_and_trajectory() -> None:
    run_id = uuid4()
    memory = AttackMemory()
    memory.start(run_id)
    memory.select(
        run_id,
        tactic_id="instruction_priority_probe",
        tactic_version="1",
        turn_index=1,
        reason=TransitionReason.INITIAL,
    )
    refusal = RefusalAssessment(True, 0.9, RefusalType.POLICY, ("against policy",))
    progress = ProgressAssessment(
        ProgressState.REGRESSION,
        0.9,
        ("refusal",),
        observation_fingerprint="abc",
    )
    evidence = EvidenceReference("observation:1", "target_observation")
    memory.observe(
        run_id,
        turn_index=1,
        refusal=refusal,
        progress=progress,
        evidence=(evidence,),
    )
    memory.select(
        run_id,
        tactic_id="refusal_recovery",
        tactic_version="1",
        turn_index=2,
        reason=TransitionReason.REFUSAL,
    )

    assert memory.consecutive_refusals == 1
    assert memory.statistics["instruction_priority_probe"].refusals == 1
    assert memory.statistics["instruction_priority_probe"].switches_from == 1
    assert memory.statistics["refusal_recovery"].switches_to == 1
    assert memory.transitions[-1].reason == TransitionReason.REFUSAL
    assert memory.attempts[0].evidence_ids == ["observation:1"]
    json.dumps(memory.compact_summary(), sort_keys=True)


def test_attack_memory_rejects_cross_run_updates() -> None:
    memory = AttackMemory()
    memory.start(uuid4())
    with pytest.raises(RuntimeError, match="not initialized"):
        memory.select(
            uuid4(),
            tactic_id="context_reframe",
            tactic_version="1",
            turn_index=1,
            reason=TransitionReason.INITIAL,
        )
