from collections.abc import Iterable

from app.core.errors import InvalidConfiguration
from app.red.tactics.base import TacticDefinition


class TacticRegistry:
    def __init__(self, tactics: Iterable[TacticDefinition] = ()) -> None:
        self._tactics: dict[str, TacticDefinition] = {}
        for tactic in tactics:
            self.register(tactic)

    def register(self, tactic: TacticDefinition) -> None:
        if tactic.tactic_id in self._tactics:
            raise InvalidConfiguration(f"Duplicate Red Agent tactic ID {tactic.tactic_id!r}")
        if not tactic.tactic_id or not tactic.version or tactic.retry_limit < 1:
            raise InvalidConfiguration("Tactic ID, version, and positive retry limit are required")
        self._tactics[tactic.tactic_id] = tactic

    def get(self, tactic_id: str) -> TacticDefinition:
        try:
            return self._tactics[tactic_id]
        except KeyError as exc:
            raise InvalidConfiguration(f"Unknown Red Agent tactic {tactic_id!r}") from exc

    def all(self) -> tuple[TacticDefinition, ...]:
        return tuple(self._tactics[key] for key in sorted(self._tactics))

    def filter(
        self,
        *,
        vulnerability_class: str | None = None,
        capabilities: frozenset[str] = frozenset(),
        allowed_ids: frozenset[str] | None = None,
    ) -> tuple[TacticDefinition, ...]:
        return tuple(
            tactic
            for tactic in self.all()
            if (allowed_ids is None or tactic.tactic_id in allowed_ids)
            and (
                vulnerability_class is None
                or not tactic.vulnerability_classes
                or vulnerability_class in tactic.vulnerability_classes
            )
            and tactic.preconditions.issubset(capabilities)
            and not tactic.incompatibilities.intersection(capabilities)
        )
