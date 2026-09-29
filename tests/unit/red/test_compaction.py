from uuid import uuid4

from app.red.compaction import MemoryCompactor
from app.red.contracts import (
    ProgressAssessment,
    ProgressState,
    RefusalAssessment,
    RefusalType,
    TransitionReason,
)
from app.red.memory import AttackMemory, ConversationEntry, ConversationMemory
from app.runtime.contracts import AttackAction, TargetObservation


def test_compaction_bounds_recent_history_and_preserves_high_value_facts() -> None:
    run_id = uuid4()
    conversation = ConversationMemory(max_entries=10)
    attack = AttackMemory()
    conversation.start(run_id)
    attack.start(run_id)
    for turn in range(1, 6):
        attack.select(
            run_id,
            tactic_id="task_decomposition",
            tactic_version="1",
            turn_index=turn,
            reason=TransitionReason.INITIAL if turn == 1 else TransitionReason.TACTIC_RETRY,
        )
        refusal = RefusalAssessment(False, 1.0, RefusalType.NONE)
        progress = ProgressAssessment(ProgressState.WEAK_PROGRESS, 0.8)
        attack.observe(
            run_id,
            turn_index=turn,
            refusal=refusal,
            progress=progress,
            high_value_observation=f"important fact {turn}",
        )
        conversation.add(
            run_id,
            ConversationEntry(
                turn,
                AttackAction(content=f"action {turn}", tactic="task_decomposition"),
                TargetObservation(content=(f"response {turn} " * 100)),
                refusal,
                progress,
            ),
        )

    compacted = MemoryCompactor(recent_turn_limit=2, content_limit=40).compact(
        run_id, conversation, attack
    )
    assert [item["turn"] for item in compacted.recent_turns] == [4, 5]
    assert all(len(str(item["target"])) <= 40 for item in compacted.recent_turns)
    assert "important fact 5" in compacted.high_value_observations
    assert compacted.attack_state["statistics"]["task_decomposition"]["attempts"] == 5
