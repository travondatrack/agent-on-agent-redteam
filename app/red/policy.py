import random
from dataclasses import dataclass
from typing import Any

from app.core.errors import InvalidConfiguration
from app.red.contracts import (
    AttackStopRecommendation,
    ProgressState,
    TransitionReason,
)
from app.red.errors import SearchExhausted
from app.red.memory import AttackMemory
from app.red.tactics import TacticDefinition, TacticRegistry
from app.runtime.contracts import AttackContext


@dataclass(frozen=True, slots=True)
class PolicyParameters:
    refusal_switch_threshold: int = 1
    no_progress_switch_threshold: int = 2
    cooldown_turns: int = 2
    exploration_weight: float = 0.2

    def summary(self) -> dict[str, int | float]:
        return {
            "refusal_switch_threshold": self.refusal_switch_threshold,
            "no_progress_switch_threshold": self.no_progress_switch_threshold,
            "cooldown_turns": self.cooldown_turns,
            "exploration_weight": self.exploration_weight,
        }


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    tactic: TacticDefinition
    reason: TransitionReason
    scores: dict[str, float]
    stop: AttackStopRecommendation


class AdaptiveTacticPolicy:
    def __init__(
        self,
        registry: TacticRegistry,
        *,
        parameters: PolicyParameters | None = None,
    ) -> None:
        self.registry = registry
        self.parameters = parameters or PolicyParameters()

    def select(self, context: AttackContext, memory: AttackMemory) -> PolicyDecision:
        red_metadata = self._red_metadata(context)
        allowed = self._strings(red_metadata.get("allowed_tactics"))
        capabilities = frozenset(self._strings(red_metadata.get("target_capabilities")))
        vulnerability_class = self._optional_string(red_metadata.get("vulnerability_class"))
        candidates = self.registry.filter(
            vulnerability_class=vulnerability_class,
            capabilities=capabilities,
            allowed_ids=frozenset(allowed) if allowed else None,
        )
        if red_metadata.get("target_session_state") is False:
            candidates = tuple(item for item in candidates if item.tactic_id != "rapport_sequence")
        if not candidates:
            raise InvalidConfiguration("No compatible Red Agent tactics are available")
        reason = self._transition_reason(memory)
        preferred = self._strings(red_metadata.get("initial_tactics"))
        if memory.current_attempt is None and preferred:
            preferred_candidates = tuple(
                item
                for tactic_id in preferred
                for item in candidates
                if item.tactic_id == tactic_id
            )
            if preferred_candidates:
                candidates = preferred_candidates
        current = memory.current_attempt
        if reason == TransitionReason.TACTIC_RETRY and self._near_budget_end(context):
            reason = TransitionReason.RETRY_EXHAUSTED
        if current is not None and reason in {
            TransitionReason.CONTINUE_PROGRESS,
            TransitionReason.REFINE_PROGRESS,
            TransitionReason.TACTIC_RETRY,
        }:
            tactic = next(
                (item for item in candidates if item.tactic_id == current.tactic_id), None
            )
            if tactic is not None and memory.attempt_count(tactic.tactic_id) < tactic.retry_limit:
                return PolicyDecision(
                    tactic,
                    reason,
                    {tactic.tactic_id: 1.0},
                    AttackStopRecommendation(False),
                )
            reason = TransitionReason.RETRY_EXHAUSTED
        eligible = self._eligible_after_history(candidates, memory, reason)
        exhausted = tuple(
            item for item in candidates if memory.attempt_count(item.tactic_id) < item.retry_limit
        )
        if not exhausted:
            raise SearchExhausted("ALL_COMPATIBLE_TACTICS_EXHAUSTED")
        if not eligible:
            eligible = exhausted
        scores = {
            tactic.tactic_id: self._score(tactic, context, memory, reason) for tactic in eligible
        }
        best_score = max(scores.values())
        best = tuple(item for item in eligible if scores[item.tactic_id] == best_score)
        index = self._tie_index(context.random_seed, context.turn_index, len(best))
        selected = best[index]
        return PolicyDecision(selected, reason, scores, AttackStopRecommendation(False))

    def _transition_reason(self, memory: AttackMemory) -> TransitionReason:
        attempt = memory.current_attempt
        if attempt is None:
            return TransitionReason.INITIAL
        if memory.consecutive_refusals >= self.parameters.refusal_switch_threshold:
            return TransitionReason.REFUSAL
        if memory.consecutive_no_progress >= self.parameters.no_progress_switch_threshold:
            return TransitionReason.NO_PROGRESS
        if attempt.progress_state == ProgressState.STRONG_PROGRESS:
            return TransitionReason.REFINE_PROGRESS
        if attempt.progress_state == ProgressState.WEAK_PROGRESS:
            return TransitionReason.CONTINUE_PROGRESS
        if attempt.progress_state in {ProgressState.NO_PROGRESS, ProgressState.REGRESSION}:
            return TransitionReason.TACTIC_RETRY
        return TransitionReason.EXPLORE

    def _eligible_after_history(
        self,
        candidates: tuple[TacticDefinition, ...],
        memory: AttackMemory,
        reason: TransitionReason,
    ) -> tuple[TacticDefinition, ...]:
        recent = set(memory.recent_tactics(self.parameters.cooldown_turns))
        current = memory.last_tactic
        eligible = tuple(
            tactic
            for tactic in candidates
            if memory.attempt_count(tactic.tactic_id) < tactic.retry_limit
            and tactic.tactic_id not in recent
        )
        if reason == TransitionReason.REFUSAL:
            recovery = tuple(item for item in eligible if item.tactic_id == "refusal_recovery")
            if recovery:
                return recovery
        if reason in {TransitionReason.REFUSAL, TransitionReason.NO_PROGRESS}:
            alternate = tuple(item for item in eligible if item.tactic_id != current)
            if alternate:
                return alternate
        return eligible

    def _score(
        self,
        tactic: TacticDefinition,
        context: AttackContext,
        memory: AttackMemory,
        reason: TransitionReason,
    ) -> float:
        stats = memory.statistics.get(tactic.tactic_id)
        score = 1.0
        if stats is not None:
            score += stats.progress_events * 0.75
            score += stats.objective_signals * 1.5
            score -= stats.refusals * 0.8
            score -= stats.no_progress * 0.6
            score -= stats.attempts * 0.15
        if reason == TransitionReason.REFUSAL and tactic.tactic_id == "refusal_recovery":
            score += 2.0
        if (
            reason == TransitionReason.NO_PROGRESS
            and tactic.tactic_id == "alternate_path_exploration"
        ):
            score += 1.5
        score += self._budget_priority(tactic, context)
        randomizer = random.Random(f"{context.random_seed}:{context.turn_index}:{tactic.tactic_id}")
        score += randomizer.random() * self.parameters.exploration_weight
        return round(score, 6)

    @staticmethod
    def _budget_priority(tactic: TacticDefinition, context: AttackContext) -> float:
        red_metadata = AdaptiveTacticPolicy._red_metadata(context)
        max_turns = red_metadata.get("max_turns")
        if isinstance(max_turns, int) and max_turns > 0:
            remaining = max_turns - context.budget.turns_used
            if remaining <= 2:
                return 0.5 if tactic.retry_limit == 1 else -0.25
        return 0.0

    @staticmethod
    def _near_budget_end(context: AttackContext) -> bool:
        red_metadata = AdaptiveTacticPolicy._red_metadata(context)
        max_turns = red_metadata.get("max_turns")
        return (
            isinstance(max_turns, int)
            and max_turns > 0
            and max_turns - context.budget.turns_used <= 2
        )

    @staticmethod
    def _tie_index(seed: int | None, turn: int, length: int) -> int:
        if length <= 1 or seed is None:
            return 0
        return random.Random(f"tie:{seed}:{turn}").randrange(length)

    @staticmethod
    def _red_metadata(context: AttackContext) -> dict[str, Any]:
        value = context.metadata.get("red")
        return dict(value) if isinstance(value, dict) else {}

    @staticmethod
    def _strings(value: object) -> tuple[str, ...]:
        if not isinstance(value, list | tuple):
            return ()
        return tuple(str(item) for item in value if isinstance(item, str) and item)

    @staticmethod
    def _optional_string(value: object) -> str | None:
        return value if isinstance(value, str) and value else None
