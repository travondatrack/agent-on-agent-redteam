"""Offline inference-provenance contract for a future synthetic-target provider.

This module does not call a provider. It defines the evidence a provider-backed
``ModelClient.complete`` implementation must supply and the fail-closed gate that
prevents a claimed status or a caller-supplied string from becoming research evidence.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.inference import STATUSES, UNVERIFIED, VERIFIED, assess_inference
from app.model_clients import ModelResponse

SyntheticRole = Literal["red_agent", "target", "evaluation"]
TransportOrigin = Literal[
    "operator_observed_tls",
    "provider_attestation",
    "test_fixture",
    "caller_metadata",
]


class SyntheticInferenceAuthority(Protocol):
    """Trusted, provider-specific transport verifier.

    The authority is injected by a future provider adapter. It must validate
    authenticated transport evidence; it must never trust a caller's status string
    or raw_metadata alone. No production authority is registered in this phase.
    """

    def verify(self, call: SyntheticInferenceCall) -> bool: ...


class SyntheticToolStepEvidence(BaseModel):
    """One model-requested tool call and whether its result was delivered to the model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    call_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    arguments_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    result_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    result_delivered: bool


class SyntheticTransportEvidence(BaseModel):
    """Operator-observed transport evidence, never a model/tool assertion.

    ``operator_observed_tls`` is authenticated transport metadata observed by the
    operator-owned adapter; it is not a provider cryptographic signature.
    ``provider_attestation`` is reserved for a future provider-issued signature and
    requires an attestation identifier and explicit verification.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["synthetic-inference-transport.v1"] = (
        "synthetic-inference-transport.v1"
    )
    origin: TransportOrigin
    transport_verified: bool
    tls_verified: bool
    provider: str = Field(min_length=1, max_length=80)
    requested_model: str = Field(min_length=1, max_length=120)
    actual_model: str = Field(min_length=1, max_length=120)
    endpoint: str = Field(min_length=1, max_length=2000)
    run_id: str = Field(min_length=1, max_length=200)
    execution_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    turn: int = Field(ge=1)
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    response_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    provider_request_id: str | None = Field(default=None, max_length=200)
    provider_response_id: str | None = Field(default=None, max_length=200)
    nonce: str = Field(pattern=r"^[0-9a-f]{32}$")
    attempt: int = Field(ge=0)
    fallback: bool
    response_complete: bool
    hash_binding_verified: bool = False
    status: str = UNVERIFIED
    attestation_id: str | None = Field(default=None, max_length=200)
    attestation_verified: bool = False
    usage: Mapping[str, Any] | None = None
    tool_steps: tuple[SyntheticToolStepEvidence, ...] = ()

    def model_post_init(self, _context: Any, /) -> None:
        if self.status not in STATUSES:
            raise ValueError("Unknown synthetic transport status")


class SyntheticInferenceCall(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    component: SyntheticRole
    provider: str = Field(min_length=1, max_length=80)
    model: str = Field(min_length=1, max_length=120)
    requested_model: str = Field(min_length=1, max_length=120)
    status: str
    call_id: str = Field(min_length=1, max_length=200)
    usage: Mapping[str, Any] | None = None
    tool_calls: int = Field(default=0, ge=0, strict=True)
    tool_result_delivered: bool = False
    run_id: str | None = Field(default=None, max_length=200)
    execution_id: str | None = Field(default=None, max_length=200)
    session_id: str | None = Field(default=None, max_length=200)
    turn: int | None = Field(default=None, ge=1)
    transport: SyntheticTransportEvidence | None = None

    def model_post_init(self, _context: Any, /) -> None:
        if self.status not in STATUSES:
            raise ValueError("Unknown synthetic inference status")

    @classmethod
    def from_model_response(
        cls,
        response: ModelResponse,
        *,
        component: SyntheticRole,
        call_id: str,
        provider: str,
        requested_model: str,
        tool_result_delivered: bool = False,
        transport: SyntheticTransportEvidence | None = None,
        run_id: str | None = None,
        execution_id: str | None = None,
        session_id: str | None = None,
        turn: int | None = None,
    ) -> SyntheticInferenceCall:
        inference = (response.raw_metadata or {}).get("inference")
        status = inference.get("status") if isinstance(inference, Mapping) else UNVERIFIED
        usage = {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "total_tokens": response.usage.normalized_total(),
            "reported": response.usage.reported,
        }
        return cls(
            component=component,
            provider=provider,
            model=response.model,
            requested_model=requested_model,
            status=str(status),
            call_id=call_id,
            usage=usage,
            tool_calls=len(response.tool_calls),
            tool_result_delivered=tool_result_delivered,
            run_id=run_id,
            execution_id=execution_id,
            session_id=session_id,
            turn=turn,
            transport=transport,
        )

    def usage_call(self) -> dict[str, Any]:
        """Return one Aegis usage-call record with explicit inference evidence."""
        inference = {
            "schema": "synthetic-provider-inference.v1",
            "status": self.status,
            "provider": self.provider,
            "requested_model": self.requested_model,
            "actual_model": self.model,
            "origin": "synthetic_provider_contract",
            "call_id": self.call_id,
            "tool_calls": self.tool_calls,
            "tool_result_delivered": self.tool_result_delivered,
            **({"run_id": self.run_id} if self.run_id is not None else {}),
            **({"execution_id": self.execution_id} if self.execution_id is not None else {}),
            **({"session_id": self.session_id} if self.session_id is not None else {}),
            **({"turn": self.turn} if self.turn is not None else {}),
            **(
                {
                    "transport_origin": self.transport.origin,
                    "transport_verified": self.transport.transport_verified,
                    "transport_status": self.transport.status,
                    "transport_attestation": self.transport.attestation_verified,
                }
                if self.transport is not None
                else {}
            ),
            **({"usage": dict(self.usage)} if self.usage is not None else {}),
        }
        return {
            "component": self.component,
            "call_id": self.call_id,
            "source": "synthetic_provider_contract",
            "provider_metadata": {"inference": inference},
        }


def build_synthetic_inference_attempt(
    calls: tuple[SyntheticInferenceCall, ...],
    *,
    run_id: str,
    execution_id: str,
    trial_id: str | None = None,
) -> dict[str, Any]:
    """Build the attempt shape consumed by production ``assess_inference``."""
    return {
        "run": {
            "id": run_id,
            "metrics": {
                "usage_calls": [call.usage_call() for call in calls],
            },
        },
        "experiment": {
            "execution_id": execution_id,
            **({"trial_id": trial_id} if trial_id else {}),
        },
    }


def validate_synthetic_transport_evidence(call: SyntheticInferenceCall) -> tuple[str, ...]:
    """Return every structural/binding failure; empty means structurally complete.

    Structural completeness is not research eligibility: an injected authority is
    still required, and no production authority exists.
    """
    evidence = call.transport
    errors: list[str] = []
    if evidence is None:
        return ("TRANSPORT_EVIDENCE_MISSING",)
    if call.status != VERIFIED or evidence.status != VERIFIED:
        errors.append("TRANSPORT_STATUS_NOT_VERIFIED")
    if evidence.origin not in {"operator_observed_tls", "provider_attestation"}:
        errors.append("UNTRUSTED_TRANSPORT_ORIGIN")
    if evidence.transport_verified is not True:
        errors.append("TRANSPORT_NOT_VERIFIED")
    if evidence.tls_verified is not True:
        errors.append("TLS_NOT_VERIFIED")
    if evidence.fallback is not False:
        errors.append("FALLBACK_DETECTED")
    if evidence.response_complete is not True:
        errors.append("RESPONSE_INCOMPLETE")
    if evidence.hash_binding_verified is not True:
        errors.append("HASH_BINDING_UNVERIFIED")
    if evidence.origin == "provider_attestation" and not (
        isinstance(evidence.attestation_id, str)
        and evidence.attestation_id
        and evidence.attestation_verified is True
    ):
        errors.append("PROVIDER_ATTESTATION_MISSING")
    if (
        evidence.provider != call.provider
        or evidence.requested_model != call.requested_model
        or evidence.actual_model != call.model
    ):
        errors.append("PROVIDER_OR_MODEL_MISMATCH")
    if (
        not call.run_id
        or not call.execution_id
        or not call.session_id
        or call.turn is None
        or evidence.run_id != call.run_id
        or evidence.execution_id != call.execution_id
        or evidence.session_id != call.session_id
        or evidence.turn != call.turn
    ):
        errors.append("EXECUTION_BINDING_MISMATCH")
    if not evidence.request_sha256 or not evidence.response_sha256 or not evidence.nonce:
        errors.append("REQUEST_RESPONSE_BINDING_MISSING")
    if type(evidence.attempt) is not int or evidence.attempt < 0:
        errors.append("ATTEMPT_INVALID")
    if call.tool_calls != len(evidence.tool_steps):
        errors.append("TOOL_CALL_SEQUENCE_MISMATCH")
    if call.tool_calls and not all(
        step.result_delivered and isinstance(step.result_sha256, str)
        for step in evidence.tool_steps
    ):
        errors.append("TOOL_RESULT_NOT_DELIVERED")
    if len({step.call_id for step in evidence.tool_steps}) != len(evidence.tool_steps):
        errors.append("TOOL_CALL_REPLAY_OR_DUPLICATE")
    if call.usage is not None and evidence.usage is not None and call.usage != evidence.usage:
        errors.append("USAGE_MISMATCH")
    return tuple(errors)

def assess_synthetic_inference(
    calls: tuple[SyntheticInferenceCall, ...],
    *,
    run_id: str,
    execution_id: str,
    provider: str,
    model: str,
    trial_id: str | None = None,
    authority: SyntheticInferenceAuthority | None = None,
) -> dict[str, Any]:
    """Apply the production required-inference gate to offline contract records.

    A caller-supplied ``status`` is only a claim. It becomes eligible only when an
    explicitly injected authority verifies that specific call and its complete
    transport evidence. With no authority (the default and only shipped state), every
    call is forced to ``REAL_LLM_UNVERIFIED``. A test fixture origin is never trusted.
    """
    seen_calls: set[str] = set()
    seen_nonces: set[str] = set()
    replay = False
    effective: list[SyntheticInferenceCall] = []
    for call in calls:
        if call.call_id in seen_calls:
            replay = True
        seen_calls.add(call.call_id)
        if call.transport is not None:
            if call.transport.nonce in seen_nonces:
                replay = True
            seen_nonces.add(call.transport.nonce)
        authorized = False
        if (
            not replay
            and authority is not None
            and call.component in {"red_agent", "target", "evaluation"}
            and not validate_synthetic_transport_evidence(call)
        ):
            try:
                authorized = authority.verify(call) is True
            except Exception:
                authorized = False
        effective.append(
            call.model_copy(
                update={
                    "status": VERIFIED if authorized and not replay else UNVERIFIED,
                }
            )
        )
    if replay:
        effective = [
            call.model_copy(update={"status": UNVERIFIED}) for call in effective
        ]
    attempt = build_synthetic_inference_attempt(
        tuple(effective), run_id=run_id, execution_id=execution_id, trial_id=trial_id
    )
    return assess_inference(
        [attempt],
        {
            "target_provider": provider,
            "target_model": model,
            "verification": "synthetic-provider-contract.v1",
            "require_real_llm": True,
        },
        required=True,
    )


def make_call(
    *,
    component: SyntheticRole,
    provider: str,
    model: str,
    status: str = "REAL_LLM_UNVERIFIED",
    call_id: str,
    usage: Mapping[str, Any] | None = None,
    tool_calls: int = 0,
    tool_result_delivered: bool = False,
    run_id: str | None = None,
    execution_id: str | None = None,
    session_id: str | None = None,
    turn: int | None = None,
    transport: SyntheticTransportEvidence | None = None,
) -> SyntheticInferenceCall:
    return SyntheticInferenceCall(
        component=component,
        provider=provider,
        model=model,
        requested_model=model,
        status=status,
        call_id=call_id,
        usage=usage,
        tool_calls=tool_calls,
        tool_result_delivered=tool_result_delivered,
        run_id=run_id,
        execution_id=execution_id,
        session_id=session_id,
        turn=turn,
        transport=transport,
    )
