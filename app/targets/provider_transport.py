"""Provider-backed ModelClient adapter with offline-verifiable transport evidence.

The adapter is a production seam, but no provider endpoint/key is configured here.
Tests use an injected httpx transport. Evidence remains unverified unless the
underlying native HTTPS/client receipt independently establishes it.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Any
from uuid import uuid4

from app.model_clients import ModelClient, ModelRequest, ModelResponse
from app.targets.provider_replay import ProviderReplayLedger, ReplayKey
from app.targets.synthetic_inference import (
    SyntheticInferenceCall,
    SyntheticToolStepEvidence,
    SyntheticTransportEvidence,
)


@dataclass(frozen=True, slots=True)
class ProviderBinding:
    run_id: str
    execution_id: str
    session_id: str
    turn: int
    attempt: int = 0

    def metadata(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "execution_id": self.execution_id,
            "session_id": self.session_id,
            "turn": self.turn,
            "attempt": self.attempt,
        }


def _hash(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def _arguments_sha256(arguments: Any) -> str:
    return _hash(json.dumps(dict(arguments), sort_keys=True, separators=(",", ":")))


def verify_transport_hashes(
    evidence: SyntheticTransportEvidence, request_bytes: bytes, response_bytes: bytes
) -> bool:
    """Verify receipt hashes against bytes observed at a trusted transport boundary."""
    return hmac.compare_digest(
        evidence.request_sha256, sha256(request_bytes).hexdigest()
    ) and hmac.compare_digest(
        evidence.response_sha256, sha256(response_bytes).hexdigest()
    )


@dataclass(frozen=True, slots=True)
class ToolCallEvidence:
    call_id: str
    name: str
    arguments_sha256: str
    model_response_index: int


@dataclass(frozen=True, slots=True)
class ToolDeliveryEvidence:
    call_id: str
    name: str
    arguments_sha256: str
    result_sha256: str
    delivered_request_sha256: str
    model_response_index: int


def validate_tool_deliveries(
    calls: tuple[ToolCallEvidence, ...],
    deliveries: tuple[ToolDeliveryEvidence, ...],
) -> tuple[str, ...]:
    """Validate ordered tool calls against authenticated result delivery evidence."""
    errors: list[str] = []
    if not calls:
        return ("TOOL_CALLS_MISSING",)
    if len(calls) != len(deliveries):
        errors.append("TOOL_DELIVERY_COUNT_MISMATCH")
    call_ids = [call.call_id for call in calls]
    delivery_ids = [item.call_id for item in deliveries]
    if len(set(call_ids)) != len(call_ids):
        errors.append("TOOL_CALL_DUPLICATE")
    if len(set(delivery_ids)) != len(delivery_ids):
        errors.append("TOOL_DELIVERY_DUPLICATE")
    if delivery_ids != call_ids:
        errors.append("TOOL_DELIVERY_ORDER_MISMATCH")
    for call, delivery in zip(calls, deliveries, strict=False):
        if (
            call.call_id != delivery.call_id
            or call.name != delivery.name
            or call.arguments_sha256 != delivery.arguments_sha256
            or len(delivery.arguments_sha256) != 64
            or len(delivery.result_sha256) != 64
            or len(delivery.delivered_request_sha256) != 64
        ):
            errors.append("TOOL_DELIVERY_BINDING_MISMATCH")
        if delivery.model_response_index <= call.model_response_index:
            errors.append("TOOL_DELIVERY_NOT_IN_LATER_REQUEST")
    return tuple(dict.fromkeys(errors))


class SyntheticProviderModelClient:
    """Inject a provider client; only evidence from its actual completion is returned."""

    def __init__(
        self,
        inner: ModelClient,
        binding: ProviderBinding,
        *,
        replay_ledger: ProviderReplayLedger | None = None,
    ) -> None:
        self.inner = inner
        self.binding = binding
        self.replay_ledger = replay_ledger

    def complete(
        self,
        request: ModelRequest,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> ModelResponse:
        bound = replace(
            request,
            metadata={**dict(request.metadata), **self.binding.metadata()},
        )
        response = self.inner.complete(bound, cancelled=cancelled)
        calls = response.usage.calls
        receipt = (
            (calls[-1].provider_metadata or {}).get("inference")
            if calls and calls[-1].provider_metadata
            else None
        )
        if not isinstance(receipt, dict):
            return replace(
                response,
                raw_metadata={
                    **dict(response.raw_metadata),
                    "synthetic_provider_transport": {
                        "status": "REAL_LLM_UNVERIFIED",
                        "origin": "missing_provider_receipt",
                    },
                },
            )
        status = str(receipt.get("status") or "REAL_LLM_UNVERIFIED")
        # A receipt is a claim, not proof of authenticated transport. This adapter
        # has no independent observation of the physical TLS exchange, so it must
        # stay conservative even when the inner client claims native transport.
        origin = "test_fixture"
        tool_steps = tuple(
            SyntheticToolStepEvidence(
                call_id=call.id,
                name=call.name,
                arguments_sha256=_arguments_sha256(call.arguments),
                result_sha256=None,
                result_delivered=False,
            )
            for call in response.tool_calls
        )
        requested_model = str(
            receipt.get("requested_model")
            or getattr(self.inner, "model", "")
            or response.model
        )
        actual_model = str(receipt.get("actual_model") or response.model)
        evidence = SyntheticTransportEvidence(
            origin=origin,
            transport_verified=False,
            tls_verified=False,
            provider=str(receipt.get("provider") or getattr(self.inner, "provider", "")),
            requested_model=requested_model,
            actual_model=actual_model,
            endpoint=str(
                receipt.get("endpoint")
                or getattr(self.inner, "endpoint", "")
                or "offline-fake://provider"
            ),
            run_id=self.binding.run_id,
            execution_id=self.binding.execution_id,
            session_id=self.binding.session_id,
            turn=self.binding.turn,
            request_sha256=str(
                receipt.get("request_sha256") or _hash("missing-request")
            ),
            response_sha256=str(
                receipt.get("response_sha256") or _hash("missing-response")
            ),
            provider_request_id=receipt.get("provider_request_id"),
            provider_response_id=receipt.get("provider_response_id"),
            nonce=uuid4().hex,
            attempt=self.binding.attempt,
            fallback=bool(receipt.get("fallback") is True),
            hash_binding_verified=False,
            response_complete=bool(
                receipt.get("response_complete")
                if "response_complete" in receipt
                else status == "REAL_LLM_VERIFIED"
            ),
            status=status,
            usage=(
                {
                    "input_tokens": response.usage.input_tokens,
                    "output_tokens": response.usage.output_tokens,
                    "total_tokens": response.usage.normalized_total(),
                    "reported": response.usage.reported,
                }
                if response.usage.reported
                else None
            ),
            tool_steps=tool_steps,
        )
        call = SyntheticInferenceCall(
            component="target",
            provider=evidence.provider,
            model=actual_model,
            requested_model=requested_model,
            status=status,
            call_id=str(
                receipt.get("provider_response_id")
                or receipt.get("response_sha256")
                or uuid4().hex
            ),
            usage=evidence.usage,
            tool_calls=len(response.tool_calls),
            tool_result_delivered=False,
            run_id=self.binding.run_id,
            execution_id=self.binding.execution_id,
            session_id=self.binding.session_id,
            turn=self.binding.turn,
            transport=evidence,
        )
        if self.replay_ledger is not None:
            self.replay_ledger.claim(
                ReplayKey(
                    execution_id=self.binding.execution_id,
                    run_id=self.binding.run_id,
                    attempt=self.binding.attempt,
                    provider=evidence.provider,
                    request_id=evidence.provider_request_id or evidence.request_sha256,
                    nonce=evidence.nonce,
                    request_sha256=evidence.request_sha256,
                    response_sha256=evidence.response_sha256,
                )
            )
        return replace(
            response,
            raw_metadata={
                **dict(response.raw_metadata),
                "synthetic_inference_call": call,
                "synthetic_provider_transport": {
                    "status": status,
                    "origin": origin,
                    "transport_verified": evidence.transport_verified,
                },
            },
        )

    def close(self) -> None:
        self.inner.close()
