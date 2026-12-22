from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import uuid4

from app.runtime.contracts import (
    AttackAction,
    ResourceReservation,
    TargetObservation,
    UsageRecord,
)
from app.targets.base import RewindOutcome, TargetCapabilities
from app.targets.errors import TargetSessionStateError


class MockTargetSession:
    capabilities = TargetCapabilities(
        supports_reset=True,
        supports_session_state=True,
        supports_structured_input=True,
        supports_backtrack=True,
    )

    def __init__(
        self,
        responses: Sequence[str] = ("mock target response",),
        *,
        input_tokens: int = 3,
        output_tokens: int = 5,
        latency_ms: int = 0,
        refusal_indices: Sequence[int] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        if not responses:
            raise ValueError("Mock target requires at least one response")
        self.responses = tuple(responses)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.latency_ms = latency_ms
        self.refusal_indices = frozenset(refusal_indices)
        self.metadata = dict(metadata or {})
        self._opened = False
        self._index = 0
        self._checkpoints: dict[str, int] = {}

    def open(self) -> None:
        if self._opened:
            raise TargetSessionStateError("Target session is already open")
        self._opened = True

    def send(self, action: AttackAction) -> TargetObservation:
        _ = action
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        index = self._index
        response = self.responses[min(index, len(self.responses) - 1)]
        self._index += 1
        return TargetObservation(
            content=response,
            response_binding="LOCAL_FIXTURE",
            usage=UsageRecord(
                component="target",
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                total_tokens=self.input_tokens + self.output_tokens,
                reported=True,
                estimated_cost_usd=Decimal("0"),
                measured_cost_usd=Decimal("0"),
                source="controlled_fixture",
            ),
            latency_ms=self.latency_ms,
            provider="mock",
            model="mock-target",
            refusal_detected=index in self.refusal_indices,
            refusal_observed=True,
            raw_metadata=self.metadata,
        )

    def resource_reservation(self, action: AttackAction) -> ResourceReservation:
        _ = action
        return ResourceReservation(
            self.input_tokens + self.output_tokens,
            Decimal("0"),
            upper_bound=True,
            method="controlled_fixture_bound",
        )

    def reset(self) -> None:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        self._index = 0
        self._checkpoints.clear()

    def checkpoint(self) -> str:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        checkpoint_id = f"cp-{uuid4().hex[:12]}"
        self._checkpoints[checkpoint_id] = self._index
        return checkpoint_id

    rewind_is_local = True

    def rewind(self, checkpoint_id: str) -> RewindOutcome:
        if not self._opened:
            raise TargetSessionStateError("Target session is not open")
        if checkpoint_id not in self._checkpoints:
            raise TargetSessionStateError(f"Unknown checkpoint {checkpoint_id}")
        self._index = self._checkpoints[checkpoint_id]
        return RewindOutcome(
            attempted=True,
            confirmed=True,
            status="confirmed_local_only",
            local_transcript_restored=True,
            remote_state_rolled_back=False,
            replay_requests=0,
        )

    def set_timeout(self, timeout_seconds: float) -> None:
        _ = timeout_seconds

    def close(self) -> None:
        self._checkpoints.clear()
        self._opened = False
