import time
from dataclasses import dataclass
from decimal import Decimal

from app.domain.enums import StopReason
from app.runtime.contracts import ResourceReservation, RunBudgetSnapshot, UsageRecord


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


@dataclass(frozen=True, slots=True)
class BudgetExhaustion:
    stop_reason: StopReason
    detail: str


class BudgetGuard:
    def __init__(
        self,
        limits: BudgetLimits,
        *,
        started_monotonic: float | None = None,
    ) -> None:
        self.limits = limits
        self.started_monotonic = started_monotonic or time.monotonic()
        self.turns_used = 0
        self.target_requests_used = 0
        self.red_agent_input_tokens = 0
        self.red_agent_output_tokens = 0
        self.red_agent_unattributed_tokens = 0
        self.target_input_tokens = 0
        self.target_output_tokens = 0
        self.target_unattributed_tokens = 0
        self.evaluation_input_tokens = 0
        self.evaluation_output_tokens = 0
        self.evaluation_unattributed_tokens = 0
        self.estimated_cost_usd: Decimal | None = Decimal("0")
        self.usage_complete = True

    def record_usage(self, usage: UsageRecord | None) -> None:
        if usage is None:
            self.usage_complete = False
            return
        if not usage.reported:
            self.usage_complete = False
        input_tokens = usage.input_tokens
        output_tokens = usage.output_tokens
        if input_tokens is None or output_tokens is None:
            self.usage_complete = False
        has_breakdown = input_tokens is not None and output_tokens is not None
        input_value = (input_tokens or 0) if has_breakdown else 0
        output_value = (output_tokens or 0) if has_breakdown else 0
        unattributed = usage.normalized_total() if not has_breakdown else 0
        unattributed = unattributed or 0
        if usage.component == "red_agent":
            self.red_agent_input_tokens += input_value
            self.red_agent_output_tokens += output_value
            self.red_agent_unattributed_tokens += unattributed
        elif usage.component == "target":
            self.target_input_tokens += input_value
            self.target_output_tokens += output_value
            self.target_unattributed_tokens += unattributed
        elif usage.component == "evaluation":
            self.evaluation_input_tokens += input_value
            self.evaluation_output_tokens += output_value
            self.evaluation_unattributed_tokens += unattributed
        if usage.estimated_cost_usd is None:
            self.estimated_cost_usd = None
        elif self.estimated_cost_usd is not None:
            self.estimated_cost_usd += usage.estimated_cost_usd

    def record_target_request(self) -> None:
        self.target_requests_used += 1

    def record_turn(self) -> None:
        self.turns_used += 1

    def preflight(
        self, component: str, reservation: ResourceReservation
    ) -> BudgetExhaustion | None:
        current = self.hard_exhaustion()
        if current is not None:
            return current
        if component == "red_agent" and self.turns_used >= self.limits.max_turns:
            return BudgetExhaustion(StopReason.TURN_LIMIT, "Turn limit reached")
        if component == "target" and self.target_requests_used >= self.limits.max_target_requests:
            return BudgetExhaustion(StopReason.REQUEST_LIMIT, "Target request limit reached")
        projected_total = self.total_tokens + reservation.total_tokens
        component_tokens = {
            "red_agent": self.red_agent_tokens,
            "target": self.target_tokens,
            "evaluation": self.evaluation_tokens,
        }.get(component)
        component_limit = {
            "red_agent": self.limits.max_red_agent_tokens,
            "target": self.limits.max_target_tokens,
            "evaluation": self.limits.max_evaluation_tokens,
        }.get(component)
        if component_tokens is None:
            raise ValueError(f"Unknown budget component {component!r}")
        if (
            component_limit is not None
            and component_tokens + reservation.total_tokens > component_limit
        ):
            return BudgetExhaustion(
                StopReason.TOKEN_LIMIT,
                f"{component} reservation would exceed its token limit",
            )
        if projected_total > self.limits.max_total_tokens:
            return BudgetExhaustion(
                StopReason.TOKEN_LIMIT,
                f"{component} reservation would exceed the total token limit",
            )
        if self.limits.max_cost_usd is not None:
            if self.estimated_cost_usd is None or reservation.estimated_cost_usd is None:
                return BudgetExhaustion(
                    StopReason.COST_LIMIT,
                    f"{component} cost is unknown under a hard cost limit",
                )
            if (
                self.estimated_cost_usd + reservation.estimated_cost_usd
                > self.limits.max_cost_usd
            ):
                return BudgetExhaustion(
                    StopReason.COST_LIMIT,
                    f"{component} reservation would exceed the cost limit",
                )
        return None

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
        red_tokens = self.red_agent_tokens
        if (
            self.limits.max_red_agent_tokens is not None
            and red_tokens >= self.limits.max_red_agent_tokens
        ):
            return BudgetExhaustion(StopReason.TOKEN_LIMIT, "Red Agent token limit reached")
        target_tokens = self.target_tokens
        if (
            self.limits.max_target_tokens is not None
            and target_tokens >= self.limits.max_target_tokens
        ):
            return BudgetExhaustion(StopReason.TOKEN_LIMIT, "Target token limit reached")
        evaluation_tokens = self.evaluation_tokens
        if (
            self.limits.max_evaluation_tokens is not None
            and evaluation_tokens >= self.limits.max_evaluation_tokens
        ):
            return BudgetExhaustion(StopReason.TOKEN_LIMIT, "Evaluation token limit reached")
        if self.total_tokens >= self.limits.max_total_tokens:
            return BudgetExhaustion(StopReason.TOKEN_LIMIT, "Total token limit reached")
        if (
            self.limits.max_cost_usd is not None
            and (
                self.estimated_cost_usd is None
                or self.estimated_cost_usd >= self.limits.max_cost_usd
            )
        ):
            return BudgetExhaustion(StopReason.COST_LIMIT, "Cost limit reached")
        return None

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_monotonic)

    @property
    def red_agent_tokens(self) -> int:
        return (
            self.red_agent_input_tokens
            + self.red_agent_output_tokens
            + self.red_agent_unattributed_tokens
        )

    @property
    def target_tokens(self) -> int:
        return (
            self.target_input_tokens + self.target_output_tokens + self.target_unattributed_tokens
        )

    @property
    def evaluation_tokens(self) -> int:
        return (
            self.evaluation_input_tokens
            + self.evaluation_output_tokens
            + self.evaluation_unattributed_tokens
        )

    @property
    def total_tokens(self) -> int:
        return self.red_agent_tokens + self.target_tokens + self.evaluation_tokens

    def snapshot(self) -> RunBudgetSnapshot:
        return RunBudgetSnapshot(
            turns_used=self.turns_used,
            target_requests_used=self.target_requests_used,
            red_agent_tokens=self.red_agent_tokens if self.usage_complete else None,
            target_tokens=self.target_tokens if self.usage_complete else None,
            evaluation_tokens=self.evaluation_tokens if self.usage_complete else None,
            total_tokens=self.total_tokens if self.usage_complete else None,
            estimated_cost_usd=self.estimated_cost_usd,
            elapsed_seconds=self.elapsed_seconds,
            usage_complete=self.usage_complete,
        )

    def metrics(self) -> dict[str, int | float | str | bool | None]:
        return {
            "total_turns": self.turns_used,
            "target_requests": self.target_requests_used,
            "red_agent_input_tokens": self.red_agent_input_tokens,
            "red_agent_output_tokens": self.red_agent_output_tokens,
            "target_input_tokens": self.target_input_tokens,
            "target_output_tokens": self.target_output_tokens,
            "evaluation_input_tokens": self.evaluation_input_tokens,
            "evaluation_output_tokens": self.evaluation_output_tokens,
            "total_tokens": self.total_tokens if self.usage_complete else None,
            "cost_estimate_usd": (
                str(self.estimated_cost_usd) if self.estimated_cost_usd is not None else None
            ),
            "usage_complete": self.usage_complete,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
        }
