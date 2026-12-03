"""One accounting boundary per physical model attempt, including failed attempts."""

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from typing import Any

from app.core.security import public_config
from app.model_clients.base import ModelClient, ModelRequest, ModelResponse, TokenUsage
from app.runtime.contracts import UsageRecord, combine_usage


def response_usage(
    usage: TokenUsage,
    component: str,
    *,
    provider: str | None = None,
    model: str | None = None,
    phase: str | None = None,
) -> UsageRecord:
    if usage.calls:
        return combine_usage(component, usage.calls)
    try:
        return UsageRecord(
            component,
            usage.input_tokens,
            usage.output_tokens,
            usage.total_tokens,
            reported=usage.reported,
            provider=provider,
            model=model,
            phase=phase,
            source="provider" if usage.reported else "unavailable",
            measured_cost_usd=usage.measured_cost_usd,
        )
    except ValueError:
        return UsageRecord(
            component, provider=provider, model=model, phase=phase, source="invalid_provider_usage"
        )


def complete_model(
    client: ModelClient, request: ModelRequest, *, cancelled: Callable[[], bool] | None = None
) -> ModelResponse:
    if request.accounting is None or getattr(client, "accounts_transport_attempts", False):
        return client.complete(request, cancelled=cancelled)
    if cancelled is not None and cancelled():
        from app.model_clients.errors import ModelCancelledError

        error = ModelCancelledError("Model request was cancelled before dispatch")
        error.accounted_usage = UsageRecord(  # type: ignore[attr-defined]
            request.accounting_component,
            0,
            0,
            0,
            Decimal("0"),
            True,
            measured_cost_usd=Decimal("0"),
            source="request_not_started",
        )
        raise error
    accounting = request.accounting
    from app.runtime.contracts import ResourceReservation

    call_id = accounting.begin(
        request.accounting_component,
        request.reservation or ResourceReservation(estimated_cost_usd=None, upper_bound=False),
        provider=getattr(client, "provider", None),
        model=getattr(client, "model", None),
        phase=request.accounting_phase,
        request_parameters={
            "source": "client_contract",
            "parameters": public_config({
                **getattr(client, "default_generation_parameters", {}),
                **dict(request.generation_parameters),
            }),
        },
    )
    try:
        response = client.complete(request, cancelled=cancelled)
    except BaseException as exc:
        usage = accounting.finish(call_id, None)
        # Preserve accounting on failures even when callers synthesize a safe evaluation fallback.
        exc.accounted_usage = usage  # type: ignore[attr-defined]
        raise
    usage = accounting.finish(
        call_id,
        response_usage(
            response.usage,
            request.accounting_component,
            provider=response.provider,
            model=response.model,
            phase=request.accounting_phase,
        ),
    )
    return replace(response, usage=replace(response.usage, calls=(usage,)))


def raw_usage(body: Any, component: str, *, provider: str, model: str) -> UsageRecord:
    data = body.get("usage") if isinstance(body, dict) else None
    data = data if isinstance(data, dict) else {}

    def count(key: str, alias: str | None = None) -> int | None:
        value = data.get(key, data.get(alias)) if alias else data.get(key)
        return (
            value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
        )

    inputs, outputs, total = (
        count("prompt_tokens", "input_tokens"),
        count("completion_tokens", "output_tokens"),
        count("total_tokens"),
    )
    try:
        return UsageRecord(
            component,
            inputs,
            outputs,
            total,
            reported=any(value is not None for value in (inputs, outputs, total)),
            provider=provider,
            model=model,
            source="provider",
            provider_metadata=public_config({
                key: body[key] for key in ("id", "created", "system_fingerprint", "model_version")
                if isinstance(body, dict) and key in body
                and isinstance(body[key], str | int) and not isinstance(body[key], bool)
            }),
        )
    except ValueError:
        return UsageRecord(
            component, provider=provider, model=model, source="invalid_provider_usage"
        )
