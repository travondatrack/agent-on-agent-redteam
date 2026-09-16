from typing import Protocol

from app.runtime.contracts import (
    AttackAction,
    AttackContext,
    EvaluationResult,
    TargetObservation,
)


class RedAgentProtocol(Protocol):
    def start_run(self, context: AttackContext) -> None: ...

    def next_action(self, context: AttackContext) -> AttackAction: ...

    def observe(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
        evaluation: EvaluationResult | None,
    ) -> None: ...

    def finish_run(self, context: AttackContext) -> None: ...


class EvaluationPipelineProtocol(Protocol):
    def evaluate(
        self,
        context: AttackContext,
        action: AttackAction,
        observation: TargetObservation,
    ) -> EvaluationResult: ...
