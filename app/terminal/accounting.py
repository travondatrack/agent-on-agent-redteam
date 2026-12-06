"""Session/setup accounting is observable but never charged to an attack-run budget."""

from typing import Any

from app.model_clients.pricing import PricingCatalog
from app.runtime.budget import BudgetGuard, BudgetLimits
from app.schemas.session import SessionState
from app.services.resource_projection import budget_breakdown as budget_breakdown


def session_accounting(state: SessionState, pricing: PricingCatalog | None = None) -> BudgetGuard:
    guard = BudgetGuard(
        BudgetLimits(10000, 10000, 2**63 - 1, None, None, None, None, 86400),
        pricing=pricing,
        scope="session",
    )

    def checkpoint() -> None:
        records = {item["call_id"]: item for item in state.resource_usage}
        records.update({item["call_id"]: item for item in guard.metrics()["usage_calls"]})
        state.resource_usage = list(records.values())

    guard.checkpoint = checkpoint
    return guard


def summarize_calls(records: list[dict[str, Any]]) -> dict[str, Any]:
    unique = {
        (("call", str(item["call_id"])) if item.get("call_id") else ("row", index)): item
        for index, item in enumerate(records)
    }
    values = list(unique.values())
    totals = [item.get("total_tokens") for item in values]
    costs = [item.get("estimated_cost_usd") for item in values]
    actual_costs = [
        item.get("measured_cost_usd")
        if item.get("measured_cost_usd") is not None
        else item.get("estimated_cost_usd")
        for item in values
    ]
    from decimal import Decimal

    def token_subtotal(reported: bool) -> int:
        return sum(
            item["total_tokens"]
            if item.get("total_tokens") is not None
            else (item.get("input_tokens") or 0) + (item.get("output_tokens") or 0)
            for item in values if (item.get("reported") is True) == reported
        )

    reported_tokens = token_subtotal(True)
    estimated_tokens = token_subtotal(False)
    return {
        "calls": len(values),
        "usage_status": "measured"
        if all(item.get("reported") and item.get("total_tokens") is not None for item in values)
        else "estimated"
        if all(value is not None for value in totals)
        else "partial"
        if any(
            item.get("total_tokens") is not None
            or item.get("input_tokens") is not None
            or item.get("output_tokens") is not None
            for item in values
        )
        else "missing",
        "cost_total_usd": str(
            sum((Decimal(str(value)) for value in actual_costs if value is not None), Decimal("0"))
        )
        if all(value is not None for value in actual_costs)
        else None,
        "observed_cost_subtotal_usd": str(
            sum((Decimal(str(value)) for value in actual_costs if value is not None), Decimal("0"))
        ),
        "measured_cost_subtotal_usd": str(
            sum(
                (Decimal(str(item["measured_cost_usd"])) for item in values
                 if item.get("measured_cost_usd") is not None),
                Decimal("0"),
            )
        ),
        "cost_status": "measured"
        if all(item.get("measured_cost_usd") is not None for item in values)
        else "estimated"
        if all(value is not None for value in actual_costs)
        else "partial"
        if any(value is not None for value in actual_costs)
        else "missing",
        "total_tokens": sum(totals) if all(isinstance(value, int) for value in totals) else None,
        # The legacy subtotal includes all known values, including estimates.
        "observed_subtotal_tokens": reported_tokens + estimated_tokens,
        "reported_subtotal_tokens": reported_tokens,
        "estimated_subtotal_tokens": estimated_tokens,
        "cost_estimate_usd": str(sum((Decimal(str(value)) for value in costs), Decimal("0")))
        if all(value is not None for value in costs)
        else None,
        "statuses": {
            status: sum(item.get("status") == status for item in values)
            for status in ("measured", "estimated", "partial", "missing")
        },
        "usage_calls": values,
    }
