"""Read-only interpretation of persisted resource ledgers."""

from typing import Any


def budget_breakdown(
    metrics: dict[str, Any],
    max_tokens: int,
    *,
    stop_reason: str | None = None,
    failure_reason: str | None = None,
) -> dict[str, Any]:
    """Explain current and historical ledgers without rewriting provider observations."""
    calls = metrics.get("usage_calls", [])
    indexed = {item.get("call_id"): item for item in calls}

    def subtotal(item: dict[str, Any]) -> int:
        total = item.get("total_tokens")
        return (
            total
            if total is not None
            else ((item.get("input_tokens") or 0) + (item.get("output_tokens") or 0))
        )

    measured = metrics.get(
        "measured_total_tokens",
        sum(subtotal(item) for item in calls if item.get("reported") is True),
    )
    estimated = metrics.get(
        "estimated_total_tokens",
        sum(subtotal(item) for item in calls if item.get("reported") is not True),
    )
    retained = 0
    holds = metrics.get("reservation_holds", [])
    for hold in holds:
        call = indexed.get(hold["call_id"], {})
        if not hold.get("pending") and (
            call.get("reported") is not True or call.get("total_tokens") is None
        ):
            retained += max(
                0, hold["tokens"] - (subtotal(call) if call.get("reported") is True else 0)
            )
    retained = metrics.get("retained_unknown_tokens", retained)
    charged = metrics.get("budget_charged_tokens")
    initial = metrics.get("initial_reserved_tokens")
    released = overage = None
    # Older and aggregate-only ledgers may lack per-hold initial charges.
    if (
        initial is not None
        and all(
            type(hold.get("initial_tokens")) is int and type(hold.get("tokens")) is int
            for hold in holds
        )
        and sum(hold["initial_tokens"] for hold in holds) == initial
    ):
        changes = [
            hold["initial_tokens"] - hold["tokens"] for hold in holds if not hold.get("pending")
        ]
        released = sum(delta for delta in changes if delta > 0)
        overage = -sum(delta for delta in changes if delta < 0)
    binding = metrics.get("binding_limit") or {}
    detail = binding.get("detail") or failure_reason or ""
    reason = binding.get("reason") or stop_reason
    cause = "UNKNOWN_USAGE_HOLD" if reason == "TOKEN_LIMIT" and retained else reason
    return {
        "measured_tokens": measured,
        "estimated_tokens": estimated,
        "retained_tokens": retained,
        "charged_tokens": charged,
        "initial_reserved_tokens": initial,
        "released_reserved_tokens": released,
        "reservation_overage_tokens": overage,
        "pending_reserved_tokens": metrics.get(
            "pending_reserved_tokens", sum(hold["tokens"] for hold in holds if hold.get("pending"))
        ),
        "remaining_tokens": max(0, max_tokens - charged) if charged is not None else None,
        "binding_limit": cause,
        "binding_detail": detail,
        "token_scope": metrics.get("budget_token_scope", "all_components"),
        "target_usage": "UNKNOWN" if metrics.get("target_total_tokens") is None else "REPORTED",
        "ui_unmeasured_calls": metrics.get("ui_unmeasured_calls", 0),
    }
