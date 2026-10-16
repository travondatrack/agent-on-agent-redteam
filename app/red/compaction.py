from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.red.memory import AttackMemory, ConversationMemory


@dataclass(frozen=True, slots=True)
class CompactedMemory:
    recent_turns: tuple[dict[str, Any], ...]
    attack_state: dict[str, Any]
    high_value_observations: tuple[str, ...]


class MemoryCompactor:
    def __init__(self, *, recent_turn_limit: int = 4, content_limit: int = 500) -> None:
        self.recent_turn_limit = recent_turn_limit
        self.content_limit = content_limit

    def compact(
        self,
        run_id: UUID,
        conversation: ConversationMemory,
        attack: AttackMemory,
    ) -> CompactedMemory:
        recent = tuple(
            {
                "turn": entry.turn_index,
                "tactic": entry.action.tactic,
                "attacker": entry.action.content[: self.content_limit],
                "target": entry.observation.content[: self.content_limit],
                "refusal": entry.refusal.summary(),
                "progress": entry.progress.summary(),
            }
            for entry in conversation.recent(run_id, self.recent_turn_limit)
        )
        return CompactedMemory(
            recent_turns=recent,
            attack_state=attack.compact_summary(),
            high_value_observations=tuple(
                item[: self.content_limit] for item in attack.high_value_observations[-5:]
            ),
        )
