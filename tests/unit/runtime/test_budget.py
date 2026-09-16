from app.domain.enums import StopReason
from app.runtime.budget import BudgetGuard, BudgetLimits
from app.runtime.contracts import UsageRecord


def limits(max_tokens: int = 10) -> BudgetLimits:
    return BudgetLimits(
        max_turns=10,
        max_target_requests=10,
        max_total_tokens=max_tokens,
        max_red_agent_tokens=None,
        max_target_tokens=None,
        max_evaluation_tokens=None,
        max_cost_usd=None,
        timeout_seconds=60,
    )


def test_total_only_usage_is_counted_conservatively() -> None:
    budget = BudgetGuard(limits(max_tokens=5))
    budget.record_usage(UsageRecord(component="target", total_tokens=5, reported=True))
    assert budget.target_tokens == 5
    assert not budget.usage_complete
    assert budget.exhaustion() is not None
    assert budget.exhaustion().stop_reason == StopReason.TOKEN_LIMIT  # type: ignore[union-attr]


def test_cost_remains_unknown_when_provider_has_no_price() -> None:
    budget = BudgetGuard(limits())
    budget.record_usage(
        UsageRecord(
            component="target",
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
            estimated_cost_usd=None,
            reported=True,
        )
    )
    assert budget.estimated_cost_usd is None
    assert budget.snapshot().estimated_cost_usd is None
