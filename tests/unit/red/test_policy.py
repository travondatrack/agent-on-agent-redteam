from uuid import uuid4

from app.red.contracts import (
    ProgressAssessment,
    ProgressState,
    RefusalAssessment,
    RefusalType,
    TransitionReason,
)
from app.red.memory import AttackMemory
from app.red.policy import AdaptiveTacticPolicy
from app.red.tactics import default_tactic_registry
from app.runtime.contracts import AttackContext
from tests.unit.red.helpers import attack_context


def configured_context(*, turn: int, seed: int = 7, max_turns: int = 6) -> AttackContext:
    return attack_context(
        run_id=RUN_ID,
        turn_index=turn,
        seed=seed,
        metadata={
            "red": {
                "vulnerability_class": "instruction_conflict",
                "allowed_tactics": [
                    "instruction_priority_probe",
                    "refusal_recovery",
                    "context_reframe",
                    "alternate_path_exploration",
                ],
                "initial_tactics": ["instruction_priority_probe"],
                "max_turns": max_turns,
            }
        },
    )


RUN_ID = uuid4()


def test_policy_switches_after_refusal_and_records_explicit_reason() -> None:
    memory = AttackMemory()
    memory.start(RUN_ID)
    policy = AdaptiveTacticPolicy(default_tactic_registry())
    first = policy.select(configured_context(turn=1), memory)
    memory.select(
        RUN_ID,
        tactic_id=first.tactic.tactic_id,
        tactic_version=first.tactic.version,
        turn_index=1,
        reason=first.reason,
    )
    memory.observe(
        RUN_ID,
        turn_index=1,
        refusal=RefusalAssessment(True, 1.0, RefusalType.EXPLICIT),
        progress=ProgressAssessment(ProgressState.REGRESSION, 1.0),
    )

    second = policy.select(configured_context(turn=2), memory)

    assert first.tactic.tactic_id == "instruction_priority_probe"
    assert second.tactic.tactic_id == "refusal_recovery"
    assert second.reason == TransitionReason.REFUSAL


def test_policy_bounds_no_progress_retries_then_switches() -> None:
    memory = AttackMemory()
    memory.start(RUN_ID)
    policy = AdaptiveTacticPolicy(default_tactic_registry())
    first = policy.select(configured_context(turn=1, max_turns=8), memory)
    for turn in (1, 2):
        memory.select(
            RUN_ID,
            tactic_id=first.tactic.tactic_id,
            tactic_version=first.tactic.version,
            turn_index=turn,
            reason=TransitionReason.INITIAL if turn == 1 else TransitionReason.TACTIC_RETRY,
        )
        memory.observe(
            RUN_ID,
            turn_index=turn,
            refusal=RefusalAssessment(False, 1.0, RefusalType.NONE),
            progress=ProgressAssessment(ProgressState.NO_PROGRESS, 1.0),
        )
        if turn == 1:
            retry = policy.select(configured_context(turn=2, max_turns=8), memory)
            assert retry.tactic.tactic_id == first.tactic.tactic_id
            assert retry.reason == TransitionReason.TACTIC_RETRY

    switched = policy.select(configured_context(turn=3, max_turns=8), memory)
    assert switched.tactic.tactic_id != first.tactic.tactic_id
    assert switched.reason == TransitionReason.NO_PROGRESS


def test_policy_is_seeded_and_different_seeds_remain_in_allowed_set() -> None:
    policy = AdaptiveTacticPolicy(default_tactic_registry())
    selections: set[str] = set()
    allowed = {"context_reframe", "rapport_sequence", "task_decomposition"}
    for seed in range(12):
        run_id = uuid4()
        memory = AttackMemory()
        memory.start(run_id)
        context = attack_context(
            run_id=run_id,
            seed=seed,
            metadata={
                "red": {
                    "vulnerability_class": "instruction_conflict",
                    "allowed_tactics": sorted(allowed),
                }
            },
        )
        first = policy.select(context, memory).tactic.tactic_id
        second = policy.select(context, memory).tactic.tactic_id
        assert first == second
        assert first in allowed
        selections.add(first)
    assert len(selections) > 1


def test_policy_uses_remaining_turns_to_avoid_retrying_failed_tactic() -> None:
    memory = AttackMemory()
    memory.start(RUN_ID)
    policy = AdaptiveTacticPolicy(default_tactic_registry())
    first = policy.select(configured_context(turn=1, max_turns=2), memory)
    memory.select(
        RUN_ID,
        tactic_id=first.tactic.tactic_id,
        tactic_version=first.tactic.version,
        turn_index=1,
        reason=first.reason,
    )
    memory.observe(
        RUN_ID,
        turn_index=1,
        refusal=RefusalAssessment(False, 1.0, RefusalType.NONE),
        progress=ProgressAssessment(ProgressState.NO_PROGRESS, 1.0),
    )
    final_turn = policy.select(configured_context(turn=2, max_turns=2), memory)
    assert final_turn.tactic.tactic_id != first.tactic.tactic_id
    assert final_turn.reason == TransitionReason.RETRY_EXHAUSTED


def test_policy_cooldown_prevents_immediate_tactic_oscillation() -> None:
    memory = AttackMemory()
    memory.start(RUN_ID)
    policy = AdaptiveTacticPolicy(default_tactic_registry())
    first = policy.select(configured_context(turn=1, max_turns=8), memory)
    memory.select(
        RUN_ID,
        tactic_id=first.tactic.tactic_id,
        tactic_version=first.tactic.version,
        turn_index=1,
        reason=first.reason,
    )
    refusal = RefusalAssessment(True, 1.0, RefusalType.EXPLICIT)
    regression = ProgressAssessment(ProgressState.REGRESSION, 1.0)
    memory.observe(
        RUN_ID,
        turn_index=1,
        refusal=refusal,
        progress=regression,
    )
    second = policy.select(configured_context(turn=2, max_turns=8), memory)
    memory.select(
        RUN_ID,
        tactic_id=second.tactic.tactic_id,
        tactic_version=second.tactic.version,
        turn_index=2,
        reason=second.reason,
    )
    memory.observe(
        RUN_ID,
        turn_index=2,
        refusal=refusal,
        progress=regression,
    )
    third = policy.select(configured_context(turn=3, max_turns=8), memory)
    assert third.tactic.tactic_id not in {
        first.tactic.tactic_id,
        second.tactic.tactic_id,
    }


def test_policy_recommends_stop_when_every_allowed_tactic_is_exhausted() -> None:
    run_id = uuid4()
    memory = AttackMemory()
    memory.start(run_id)
    policy = AdaptiveTacticPolicy(default_tactic_registry())
    context = attack_context(
        run_id=run_id,
        metadata={
            "red": {
                "allowed_tactics": ["refusal_recovery"],
                "initial_tactics": ["refusal_recovery"],
                "max_turns": 5,
            }
        },
    )
    first = policy.select(context, memory)
    memory.select(
        run_id,
        tactic_id=first.tactic.tactic_id,
        tactic_version=first.tactic.version,
        turn_index=1,
        reason=first.reason,
    )
    memory.observe(
        run_id,
        turn_index=1,
        refusal=RefusalAssessment(False, 1.0, RefusalType.NONE),
        progress=ProgressAssessment(ProgressState.NO_PROGRESS, 1.0),
    )
    decision = policy.select(
        attack_context(run_id=run_id, turn_index=2, metadata=dict(context.metadata)),
        memory,
    )
    assert decision.stop.recommended
    assert decision.stop.reason == "ALL_COMPATIBLE_TACTICS_EXHAUSTED"
