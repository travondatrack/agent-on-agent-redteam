"""Call ledger and conservative admission control; observations are never reservations."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from threading import RLock
from typing import Any
from uuid import uuid4

from app.domain.enums import StopReason
from app.model_clients.pricing import PricingCatalog
from app.runtime.contracts import (
    ResourceBudgetExceeded,
    ResourceReservation,
    RunBudgetSnapshot,
    UsageRecord,
    combine_usage,
)
from app.schemas.resource_limits import validate_provider_call_limits

COMPONENTS = ("red_agent", "target", "evaluation")


@dataclass(frozen=True, slots=True)
class BudgetLimits:
    max_turns: int
    max_target_requests: int
    max_total_tokens: int
    max_red_agent_tokens: int | None
    max_target_tokens: int | None
    max_evaluation_tokens: int | None
    max_cost_usd: Decimal | None
    timeout_seconds: float
    policy: str = "conservative"
    max_provider_calls: int | None = None
    unmeasured_ui_authorized: bool = False
    provider_call_limits: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        validate_provider_call_limits(self.max_provider_calls, self.provider_call_limits)
        object.__setattr__(self, "provider_call_limits", dict(self.provider_call_limits))
        if self.unmeasured_ui_authorized and (
            self.policy != "conservative" or self.max_cost_usd is not None
            or self.max_provider_calls is not None or self.max_target_tokens is not None
        ):
            raise ValueError(
                "Unmeasured UI mode cannot enforce target token/cost/provider bounds"
            )
        if self.max_provider_calls is not None and (
            type(self.max_provider_calls) is not int or self.max_provider_calls < 1
        ):
            raise ValueError("Provider-call limit must be a positive integer")


@dataclass(frozen=True, slots=True)
class BudgetExhaustion:
    stop_reason: StopReason
    detail: str
    metadata: dict[str, Any] = field(default_factory=dict)


class BudgetGuard:
    def __init__(
        self,
        limits: BudgetLimits,
        *,
        started_monotonic: float | None = None,
        pricing: PricingCatalog | None = None,
        checkpoint: Callable[[], None] | None = None,
        scope: str = "run",
    ) -> None:
        if limits.policy not in {"conservative", "strict"}:
            raise ValueError("Unknown budget policy")
        self.limits = limits
        self.started_monotonic = (
            time.monotonic() if started_monotonic is None else started_monotonic
        )
        self.turns_used = 0
        self.host_diagnostic_turns = 0
        self.assessed_turns = 0
        self.target_requests_used = 0
        self.initialization_target_requests_used = 0
        self.pricing = pricing
        self.checkpoint = checkpoint
        self.scope = scope
        self._records: dict[str, UsageRecord] = {}
        self._reservations: dict[str, ResourceReservation] = {}
        self._charges: dict[str, int] = {}
        self._metadata: dict[str, dict[str, Any]] = {}
        self._pending: set[str] = set()
        # Admission slots never return, even when an attempt fails before sending.
        self._provider_attempts: dict[str, str] = {}
        self._initial_charges: dict[str, int] = {}
        self._ui_calls: set[str] = set()
        self.binding_limit: dict[str, Any] | None = None
        self._admission_lock = RLock()

    def begin_ui_observation(self) -> str:
        """Explicit engineering scope: admit a UI operation, not provider consumption.

        No token reservation is created or released. Target usage remains unknown,
        outside the declared Red/Judge token budget. Normal admission is unchanged.
        """
        if not self.limits.unmeasured_ui_authorized:
            raise ValueError("Unmeasured UI operations require explicit authorization")
        problem = self.exhaustion()
        if problem is not None:
            raise ResourceBudgetExceeded(problem.stop_reason, problem.detail)
        call_id = str(uuid4())
        self._ui_calls.add(call_id)
        self._pending.add(call_id)
        self._records[call_id] = UsageRecord(
            "target", call_id=call_id, provider="browser", phase="target_ui_request",
            scope="ui_unmeasured", source="in_flight_ui_unmeasured",
        )
        self._notify()
        return call_id

    def _notify(self) -> None:
        if self.checkpoint is not None:
            self.checkpoint()

    def priced_reservation(
        self,
        reservation: ResourceReservation,
        *,
        provider: str | None = None,
        model: str | None = None,
    ) -> ResourceReservation:
        if self.pricing is not None and reservation.estimated_cost_usd is None:
            price = self.pricing.get(provider or "", model or "")
            if price is not None and reservation.total_tokens > 0:
                reservation = replace(
                    reservation,
                    estimated_cost_usd=(
                        Decimal(reservation.total_tokens)
                        * max(price.input_per_million_usd, price.output_per_million_usd)
                        / Decimal(1_000_000)
                    ),
                )
        return reservation

    def begin(self, component: str, reservation: ResourceReservation, **metadata: Any) -> str:
        # Admit and record the slot atomically, including concurrent HTTP callbacks.
        with self._admission_lock:
            return self._begin(component, reservation, **metadata)

    def _begin(self, component: str, reservation: ResourceReservation, **metadata: Any) -> str:
        reservation = self.priced_reservation(
            reservation, provider=metadata.get("provider"), model=metadata.get("model")
        )
        problem = self.preflight(component, reservation)
        if problem is not None:
            self.binding_limit = {
                **problem.metadata, "reason": problem.stop_reason.value, "detail": problem.detail,
            }
            phase = metadata.get("phase")
            if phase in ("generation", "proposal_review", "judge", "http_transport_attempt",
                         "reserved_http_transport_attempt"):
                self.binding_limit["phase"] = phase
            raise ResourceBudgetExceeded(problem.stop_reason, problem.detail)
        call_id = str(uuid4())
        self._metadata[call_id] = {"component": component, **metadata}
        self._reservations[call_id] = reservation
        charge = reservation.total_tokens
        if not reservation.upper_bound and charge == 0:
            charge = max(0, self.limits.max_total_tokens - self.total_tokens)
            component_limit = getattr(self.limits, f"max_{component}_tokens")
            if component_limit is not None:
                charge = min(charge, max(0, component_limit - self._charged(component)))
        self._charges[call_id] = charge
        self._initial_charges[call_id] = charge
        self._pending.add(call_id)
        if reservation.provider_calls == 1:
            self._provider_attempts[call_id] = component
        self._records[call_id] = UsageRecord(
            component, call_id=call_id, scope=self.scope, source="in_flight", **metadata
        )
        self._notify()
        return call_id

    def finish(
        self, call_id: str, usage: UsageRecord | None, *, started: bool = True
    ) -> UsageRecord:
        if call_id not in self._pending:
            return self._records[call_id]
        if call_id in self._ui_calls:
            if usage is not None:
                raise ValueError("UI observations cannot assert provider consumption")
            record = self._records[call_id]
            self._records[call_id] = replace(record, source="ui_interaction_unmeasured")
            self._pending.remove(call_id)
            self._notify()
            return self._records[call_id]
        metadata = self._metadata[call_id]
        if usage is not None and usage.calls:
            # A component aggregate is a logical wrapper, not another provider call.
            leaves = combine_usage(metadata["component"], usage.calls).calls
            if any(leaf.call_id == call_id for leaf in leaves):
                raise ValueError("Usage aggregate cannot reference itself")
            # Validate before changing any records or releasing the wrapper hold.
            for leaf in leaves:
                if leaf.component != metadata["component"]:
                    raise ValueError("Usage aggregate cannot change budget component")
                if leaf.call_id in self._records and self._records[leaf.call_id] != leaf:
                    raise ValueError("Conflicting usage for an existing call ID")
            held = self._reservations[call_id]
            charge = self._charges[call_id]
            unadmitted = [leaf for leaf in leaves if leaf.call_id not in self._records]
            self._pending.remove(call_id)
            for mapping in (
                self._records, self._charges, self._metadata, self._reservations,
                self._initial_charges,
            ):
                mapping.pop(call_id, None)
            adopted = []
            for leaf in leaves:
                leaf_id = leaf.call_id or str(uuid4())
                self.record_usage(replace(leaf, call_id=leaf_id), _checkpoint=False)
                adopted.append(self._records[leaf_id])
            unresolved = [
                leaf for leaf in adopted if not leaf.reported or leaf.normalized_total() is None
            ]
            if unadmitted and unresolved:
                # Post-hoc estimates/partial results cannot release a prior hold.
                first = unresolved[0]
                assert first.call_id is not None
                allocated = sum(
                    self._charges[leaf.call_id] for leaf in adopted if leaf.call_id is not None
                )
                self._charges[first.call_id] += max(0, charge - allocated)
                if first.call_id not in self._reservations:
                    self._reservations[first.call_id] = replace(
                        held,
                        total_tokens=self._charges[first.call_id],
                        upper_bound=False,
                        provider_calls=None,
                        method="aggregate_unreconciled",
                    )
            if unadmitted:
                # Retain the original cost admission when leaf cost is unavailable.
                missing_cost = next(
                    (
                        leaf
                        for leaf in adopted
                        if leaf.call_id is not None and self._record_cost(leaf.call_id) is None
                    ),
                    None,
                )
                if missing_cost is not None and missing_cost.call_id is not None:
                    self._reservations[missing_cost.call_id] = replace(
                        held,
                        total_tokens=self._charges[missing_cost.call_id],
                        upper_bound=False,
                        provider_calls=None,
                        method="aggregate_unreconciled",
                    )
            self._notify()
            return combine_usage(metadata["component"], tuple(adopted))
        if not started:
            provider_metadata = usage.provider_metadata if usage is not None else None
            usage = UsageRecord(
                metadata["component"],
                0,
                0,
                0,
                Decimal("0"),
                True,
                source="request_not_started",
                measured_cost_usd=Decimal("0"),
                provider_metadata=provider_metadata,
            )
        usage = usage or UsageRecord(metadata["component"], source="unavailable_after_start")
        if usage.source == "target_reported":
            usage = replace(usage, reported=False)
        usage = replace(
            usage,
            call_id=call_id,
            scope=self.scope,
            provider=usage.provider or metadata.get("provider"),
            model=usage.model or metadata.get("model"),
            phase=usage.phase or metadata.get("phase"),
            request_parameters=(
                usage.request_parameters
                if usage.request_parameters is not None
                else metadata.get("request_parameters")
            ),
        )
        if self.pricing is not None:
            usage = self.pricing.apply(usage)
        self._records[call_id] = usage
        self._pending.remove(call_id)
        observed = usage.normalized_total()
        subtotal = (usage.input_tokens or 0) + (usage.output_tokens or 0)
        if usage.reported and observed is not None:
            self._charges[call_id] = observed
        else:
            self._charges[call_id] = max(self._charges[call_id], observed or subtotal)
        self._notify()
        return usage

    def record_usage(
        self, usage: UsageRecord | None, *, component: str | None = None, _checkpoint: bool = True
    ) -> None:
        if usage is not None and usage.calls:
            for call in usage.calls:
                self.record_usage(call, _checkpoint=_checkpoint)
            return
        usage = usage or UsageRecord(component or "target")
        if usage.source == "target_reported":
            usage = replace(usage, reported=False)
        if usage.call_id in self._records:
            if self._records[usage.call_id] != usage:
                raise ValueError("Conflicting usage for an existing call ID")
            return
        call_id = usage.call_id or str(uuid4())
        charge = usage.normalized_total()
        if charge is None:
            charge = max(
                (usage.input_tokens or 0) + (usage.output_tokens or 0),
                self.limits.max_total_tokens - self.total_tokens,
            )
        self._records[call_id] = replace(usage, call_id=call_id)
        self._charges[call_id] = charge
        if _checkpoint:
            self._notify()

    def _usage(self, component: str | None = None) -> UsageRecord:
        return combine_usage(
            component or "all",
            tuple(
                value
                for value in self._records.values()
                if component is None or value.component == component
            ),
        )

    def _charged(self, component: str | None = None) -> int:
        return sum(
            value
            for key, value in self._charges.items()
            if component is None or self._records[key].component == component
        )

    @property
    def total_tokens(self) -> int:
        """Budget charge (includes holds), never an observed token total."""
        return self._charged()

    @property
    def red_agent_tokens(self) -> int:
        return self._charged("red_agent")

    @property
    def target_tokens(self) -> int:
        return self._charged("target")

    @property
    def evaluation_tokens(self) -> int:
        return self._charged("evaluation")

    @property
    def usage_complete(self) -> bool:
        return (
            all(
                item.reported and item.normalized_total() is not None
                for item in self._records.values()
            )
            and not self._pending
        )

    @property
    def estimated_cost_usd(self) -> Decimal | None:
        return self._usage().estimated_cost_usd

    def record_target_request(self) -> None:
        self.target_requests_used += 1

    def admit_initialization_target_request(self) -> None:
        with self._admission_lock:
            problem = self.exhaustion()
            if problem is not None:
                raise ResourceBudgetExceeded(problem.stop_reason, problem.detail)
            self.record_target_request()
            self.initialization_target_requests_used += 1

    def close_pending(self) -> None:
        """An interrupted operation may have executed; retain its hold as unknown."""
        for call_id in tuple(self._pending):
            self.finish(call_id, None)

    def record_turn(self) -> None:
        self.turns_used += 1

    def preflight(
        self, component: str, reservation: ResourceReservation
    ) -> BudgetExhaustion | None:
        if component not in COMPONENTS:
            raise ValueError(f"Unknown budget component {component!r}")
        current = self.hard_exhaustion()
        if current is not None:
            return current
        if component == "red_agent" and self.turns_used >= self.limits.max_turns:
            return BudgetExhaustion(StopReason.TURN_LIMIT, "Turn limit reached")
        if (
            component == "target"
            and reservation.provider_calls != 1
            and self.target_requests_used >= self.limits.max_target_requests
        ):
            return BudgetExhaustion(StopReason.REQUEST_LIMIT, "Target request limit reached")
        if self.limits.max_provider_calls is not None and reservation.provider_calls != 1:
            return BudgetExhaustion(
                StopReason.REQUEST_LIMIT,
                "Provider-call limit requires admission at each physical transport attempt",
            )
        call_limit = self.limits.provider_call_limits.get(component)
        calls_used = sum(value == component for value in self._provider_attempts.values())
        if call_limit is not None and calls_used >= call_limit:
            return BudgetExhaustion(
                StopReason.REQUEST_LIMIT,
                f"{component} physical provider-call limit reached",
                {"scope": component, "resource": "provider_calls", "limit": call_limit,
                 "used": calls_used, "requested": 1, "remaining": 0},
            )
        if self.limits.policy == "strict" and not reservation.upper_bound:
            return BudgetExhaustion(
                StopReason.TOKEN_LIMIT, "Strict budget requires a certified token upper bound"
            )
        limit = getattr(self.limits, f"max_{component}_tokens")
        if limit is not None and self._charged(component) + reservation.total_tokens > limit:
            return BudgetExhaustion(
                StopReason.TOKEN_LIMIT, f"{component} reservation would exceed its token limit"
            )
        if self.total_tokens + reservation.total_tokens > self.limits.max_total_tokens:
            return BudgetExhaustion(
                StopReason.TOKEN_LIMIT,
                f"{component} reservation would exceed the total token limit",
            )
        if self.limits.max_cost_usd is not None:
            costs = [self._record_cost(key) for key in self._records]
            if any(cost is None for cost in costs) or reservation.estimated_cost_usd is None:
                return BudgetExhaustion(
                    StopReason.COST_LIMIT, f"{component} cost is unknown under a cost limit"
                )
            known = sum((cost for cost in costs if cost is not None), Decimal("0"))
            if known + reservation.estimated_cost_usd > self.limits.max_cost_usd:
                return BudgetExhaustion(
                    StopReason.COST_LIMIT, f"{component} reservation would exceed the cost limit"
                )
        return None

    def _record_cost(self, key: str) -> Decimal | None:
        usage = self._records[key]
        cost = (
            usage.measured_cost_usd
            if usage.measured_cost_usd is not None
            else usage.estimated_cost_usd
        )
        if (
            key in self._pending
            or usage.normalized_total() is None
            or not usage.reported
            or cost is None
        ):
            held = self._reservations.get(key)
            if held is None or held.estimated_cost_usd is None:
                return None
            return max(cost or Decimal("0"), held.estimated_cost_usd)
        return cost

    def exhaustion(self) -> BudgetExhaustion | None:
        hard = self.hard_exhaustion()
        if hard is not None:
            return hard
        if self.target_requests_used >= self.limits.max_target_requests:
            return BudgetExhaustion(StopReason.REQUEST_LIMIT, "Target request limit reached")
        if self.turns_used >= self.limits.max_turns:
            return BudgetExhaustion(StopReason.TURN_LIMIT, "Turn limit reached")
        return None

    def hard_exhaustion(self) -> BudgetExhaustion | None:
        if self.elapsed_seconds >= self.limits.timeout_seconds:
            return BudgetExhaustion(StopReason.TIMEOUT, "Whole-run timeout reached")
        for component in COMPONENTS:
            limit = getattr(self.limits, f"max_{component}_tokens")
            if limit is not None and self._charged(component) >= limit:
                return BudgetExhaustion(StopReason.TOKEN_LIMIT, f"{component} token limit reached")
        if self.total_tokens >= self.limits.max_total_tokens:
            return BudgetExhaustion(StopReason.TOKEN_LIMIT, "Total token limit reached")
        if self.limits.max_cost_usd is not None:
            costs = [self._record_cost(key) for key in self._records]
            if (
                any(cost is None for cost in costs)
                or sum((cost for cost in costs if cost is not None), Decimal("0"))
                >= self.limits.max_cost_usd
            ):
                return BudgetExhaustion(
                    StopReason.COST_LIMIT, "Cost limit reached or consumption unknown"
                )
        if self.limits.max_provider_calls is not None:
            if any(
                key not in self._provider_attempts and item.source != "request_not_started"
                for key, item in self._records.items()
            ):
                return BudgetExhaustion(
                    StopReason.REQUEST_LIMIT, "Unadmitted provider work under a physical-call limit"
                )
            if len(self._provider_attempts) >= self.limits.max_provider_calls:
                return BudgetExhaustion(
                    StopReason.REQUEST_LIMIT, "Physical provider-call limit reached",
                    {"scope": "run", "resource": "provider_calls",
                     "limit": self.limits.max_provider_calls, "used": len(self._provider_attempts),
                     "requested": 1, "remaining": 0},
                )
        return None

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_monotonic)

    def snapshot(self) -> RunBudgetSnapshot:
        return RunBudgetSnapshot(
            self.turns_used,
            self.target_requests_used,
            self._usage("red_agent").normalized_total(),
            self._usage("target").normalized_total(),
            self._usage("evaluation").normalized_total(),
            self._usage().normalized_total(),
            self.estimated_cost_usd,
            self.elapsed_seconds,
            self.usage_complete,
            self.total_tokens,
            self.evaluation_tokens,
        )

    def metrics(self) -> dict[str, Any]:
        aggregate = self._usage()
        observed = sum(item.observed_subtotal() for item in self._records.values())
        costs = [self._record_cost(key) for key in self._records]
        actual_costs = [
            item.measured_cost_usd
            if item.measured_cost_usd is not None
            else item.estimated_cost_usd
            for item in self._records.values()
        ]
        values: dict[str, Any] = {
            "usage_schema": "usage.v3",
            "observed_cost_usd": str(
                sum((cost for cost in actual_costs if cost is not None), Decimal("0"))
            ),
            "cost_total_usd": str(
                sum((cost for cost in actual_costs if cost is not None), Decimal("0"))
            )
            if all(cost is not None for cost in actual_costs)
            else None,
            "cost_status": "measured"
            if all(item.measured_cost_usd is not None for item in self._records.values())
            else "estimated"
            if all(cost is not None for cost in actual_costs)
            else "partial"
            if any(cost is not None for cost in actual_costs)
            else "missing",
            "pricing": self.pricing.manifest() if self.pricing else None,
            "accounting_scope": self.scope,
            "budget_policy": self.limits.policy,
            "total_turns": self.turns_used,
            "host_diagnostic_turns": self.host_diagnostic_turns,
            "assessed_turns": self.assessed_turns,
            "target_requests": self.target_requests_used,
            "initialization_target_requests": self.initialization_target_requests_used,
            "execution_target_requests": (
                self.target_requests_used - self.initialization_target_requests_used
            ),
            "total_tokens": aggregate.normalized_total(),
            "usage_status": aggregate.status,
            "observed_total_tokens": observed,
            "budget_charged_tokens": self.total_tokens,
            "budget_token_scope": (
                "framework_red_judge_only" if self.limits.unmeasured_ui_authorized
                else "all_components"
            ),
            "budget_remaining_tokens": max(0, self.limits.max_total_tokens - self.total_tokens),
            "measured_total_tokens": sum(
                item.observed_subtotal() for item in self._records.values() if item.reported
            ),
            "estimated_total_tokens": sum(
                item.observed_subtotal() for item in self._records.values() if not item.reported
            ),
            "initial_reserved_tokens": sum(self._initial_charges.values()),
            "pending_reserved_tokens": sum(
                self._charges.get(key, 0) for key in self._pending
            ),
            "retained_unknown_tokens": sum(
                max(0, self._charges[key] - (
                    self._records[key].observed_subtotal() if self._records[key].reported else 0
                )) for key in self._reservations
                if key not in self._pending and (
                    not self._records[key].reported
                    or self._records[key].normalized_total() is None
                )
            ),
            "ui_unmeasured_calls": len(self._ui_calls),
            "ui_target_cost_status": "UNKNOWN" if self._ui_calls else None,
            "binding_limit": self.binding_limit,
            "pending_calls": len(self._pending),
            "max_provider_calls": self.limits.max_provider_calls,
            "provider_call_limits": dict(self.limits.provider_call_limits),
            "provider_calls_remaining_by_component": {
                component: min(
                    max(0, self.limits.max_provider_calls - len(self._provider_attempts)),
                    max(0, self.limits.provider_call_limits.get(
                        component, self.limits.max_provider_calls
                    ) - sum(value == component for value in self._provider_attempts.values())),
                ) if self.limits.max_provider_calls is not None else None
                for component in COMPONENTS
            },
            "provider_calls_admitted": len(self._provider_attempts),
            "provider_calls_by_component": {
                component: sum(value == component for value in self._provider_attempts.values())
                for component in COMPONENTS
            },
            "provider_call_count_complete": all(
                key in self._provider_attempts or item.source == "request_not_started"
                for key, item in self._records.items()
            ),
            "cost_estimate_usd": str(aggregate.estimated_cost_usd)
            if aggregate.estimated_cost_usd is not None
            else None,
            "budget_charged_cost_usd": str(
                sum((cost for cost in costs if cost is not None), Decimal("0"))
            )
            if all(cost is not None for cost in costs)
            else None,
            "usage_complete": self.usage_complete,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "usage_calls": [item.as_dict() for item in self._records.values()],
            "reservation_holds": [
                {
                    "call_id": key,
                    "tokens": self._charges[key],
                    "initial_tokens": self._initial_charges.get(key),
                    "requested_tokens": self._reservations[key].total_tokens,
                    "pending": key in self._pending,
                    "upper_bound": self._reservations[key].upper_bound,
                    "method": self._reservations[key].method,
                    "provider_calls": self._reservations[key].provider_calls,
                    "reserved_cost_usd": str(self._reservations[key].estimated_cost_usd)
                    if self._reservations[key].estimated_cost_usd is not None
                    else None,
                }
                for key in self._reservations
            ],
        }
        for component in COMPONENTS:
            usage = self._usage(component)
            values.update(
                {
                    f"{component}_observed_total_tokens": sum(
                        item.observed_subtotal()
                        for item in self._records.values()
                        if item.component == component
                    ),
                    f"{component}_input_tokens": usage.input_tokens,
                    f"{component}_output_tokens": usage.output_tokens,
                    f"{component}_total_tokens": usage.normalized_total(),
                    f"{component}_usage_status": usage.status,
                }
            )
        return values
