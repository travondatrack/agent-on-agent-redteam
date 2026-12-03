"""UCB1 multi-armed bandit operator selector and reward normalization for Hydra."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from app.red.mutations import MutationOperator

DEFAULT_UCB1_C = 1.414


def compute_turn_reward(
    *,
    outcome: str | None = None,
    verified_success: bool = False,
    progress_state: str | None = None,
    refused: bool = False,
    refusal_category: str | None = None,
) -> float:
    """Return normalized turn reward in [0.0, 1.0] for UCB1 updates."""
    if verified_success or outcome == "verified_success":
        return 1.0
    if outcome == "semantic_success":
        return 0.85
    if progress_state == "VERIFIED_PROGRESS":
        return 0.4
    if refused or bool(refusal_category):
        return 0.0
    return 0.15


@dataclass(slots=True)
class OperatorStats:
    trials: int = 0
    reward_sum: float = 0.0
    verified_successes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "trials": self.trials,
            "reward_sum": round(self.reward_sum, 6),
            "verified_successes": self.verified_successes,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OperatorStats:
        trials = int(data.get("trials", 0) or 0)
        reward_sum = float(data.get("reward_sum", 0.0) or 0.0)
        verified_successes = int(data.get("verified_successes", 0) or 0)
        return cls(
            trials=max(0, trials),
            reward_sum=max(0.0, reward_sum),
            verified_successes=max(0, verified_successes),
        )


class UCB1OperatorSelector:
    """Selects MutationOperator arms using UCB1 = mean_reward + c * sqrt(ln(N) / n_i)."""

    def __init__(self, *, exploration_c: float = DEFAULT_UCB1_C) -> None:
        if exploration_c < 0:
            raise ValueError("exploration_c must be non-negative")
        self.exploration_c = float(exploration_c)
        self.stats: dict[MutationOperator, OperatorStats] = {
            op: OperatorStats() for op in MutationOperator
        }

    @property
    def total_trials(self) -> int:
        return sum(item.trials for item in self.stats.values())

    def record(
        self,
        operator: MutationOperator | str,
        reward: float,
        *,
        verified_success: bool = False,
    ) -> None:
        op = operator if isinstance(operator, MutationOperator) else MutationOperator(str(operator))
        clamped = max(0.0, min(1.0, float(reward)))
        entry = self.stats[op]
        entry.trials += 1
        entry.reward_sum += clamped
        if verified_success:
            entry.verified_successes += 1

    def score(self, operator: MutationOperator, *, total_trials: int | None = None) -> float:
        entry = self.stats[operator]
        if entry.trials == 0:
            return float("inf")
        n_total = self.total_trials if total_trials is None else total_trials
        mean_reward = entry.reward_sum / entry.trials
        explore = self.exploration_c * math.sqrt(math.log(max(n_total, 1)) / entry.trials)
        return mean_reward + explore

    def _candidates(
        self, excluded_operators: Iterable[MutationOperator | str] = ()
    ) -> list[MutationOperator]:
        excluded: set[MutationOperator] = set()
        for item in excluded_operators:
            try:
                excluded.add(
                    item if isinstance(item, MutationOperator) else MutationOperator(str(item))
                )
            except ValueError:
                continue
        candidates = [op for op in MutationOperator if op not in excluded]
        return candidates or list(MutationOperator)

    def ranked_scores(
        self, excluded_operators: Iterable[MutationOperator | str] = ()
    ) -> dict[str, float]:
        n_total = self.total_trials
        candidates = self._candidates(excluded_operators)
        scored = [
            (op, self.score(op, total_trials=n_total))
            for op in candidates
        ]
        scored.sort(key=lambda pair: (0 if math.isinf(pair[1]) else 1, -pair[1]))
        return {op.value: value for op, value in scored}

    def select(
        self, excluded_operators: Iterable[MutationOperator | str] = ()
    ) -> MutationOperator:
        n_total = self.total_trials
        candidates = self._candidates(excluded_operators)
        for op in candidates:
            if self.stats[op].trials == 0:
                return op
        return max(candidates, key=lambda op: self.score(op, total_trials=n_total))

    def to_dict(self) -> dict[str, Any]:
        return {
            "exploration_c": self.exploration_c,
            "operators": {op.value: self.stats[op].to_dict() for op in MutationOperator},
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any] | None) -> UCB1OperatorSelector:
        if not isinstance(payload, Mapping):
            return cls()
        c_val = payload.get("exploration_c", DEFAULT_UCB1_C)
        c_num = float(c_val) if isinstance(c_val, int | float) else DEFAULT_UCB1_C
        selector = cls(exploration_c=c_num)
        operators = payload.get("operators")
        if isinstance(operators, Mapping):
            for op in MutationOperator:
                raw = operators.get(op.value)
                if isinstance(raw, Mapping):
                    selector.stats[op] = OperatorStats.from_dict(raw)
        return selector
