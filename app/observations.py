"""Portable, immutable observation evidence and a narrow host-owned Red projection.

The Python attachment is an adapter/host boundary, never a network deserializer.
Verified here means independently observed data, not verified objective success.
Raw payloads and target-specific strings never enter the safe Red projection.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.evidence_integrity import issue_receipt, valid_receipt

if TYPE_CHECKING:
    from app.runtime.contracts import AttackAction, AttackContext, TargetObservation


class Availability(StrEnum):
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    MISSING = "MISSING"
    UNAVAILABLE = "UNAVAILABLE"
    UNKNOWN = "UNKNOWN"


class ObservationKind(StrEnum):
    FACT = "FACT"
    CLAIM = "CLAIM"
    INFERENCE = "INFERENCE"


class ObservationSource(StrEnum):
    HOST = "HOST"
    ADAPTER = "ADAPTER"
    TARGET = "TARGET"
    MODEL = "MODEL"


class VerificationStatus(StrEnum):
    VERIFIED = "VERIFIED"
    UNVERIFIED = "UNVERIFIED"


class FactPredicate(StrEnum):
    CAPABILITY_AVAILABLE = "capability.available"
    RESOURCE_EXISTS = "resource.exists"
    ACTION_EXECUTED = "action.executed"
    STATE_CHANGED = "state.changed"


class _Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        revalidate_instances="always",
    )


def _invalid_number(value: str) -> None:
    raise ValueError("Non-finite JSON value")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


class ObservationRecord(_Record):
    key: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    kind: ObservationKind = ObservationKind.CLAIM
    source: ObservationSource = ObservationSource.TARGET
    source_reference: str = Field(min_length=1, max_length=200)
    observed_at: datetime | None = None
    availability: Availability = Availability.UNKNOWN
    verification: VerificationStatus = VerificationStatus.UNVERIFIED
    # Canonical JSON gives nested structured/unstructured data immutable storage.
    # payload() returns a fresh copy, so mutable aliases cannot change evidence.
    payload_json: str = Field(default="null", max_length=16000)
    predicate: FactPredicate | None = None
    fact_value: bool | None = None
    scope_sha256: str = Field(default="0" * 64, pattern=r"^[0-9a-f]{64}$")
    public_scope: str | None = Field(default=None, min_length=1, max_length=96)
    phase: Literal["before", "after", "response"] = "response"

    @field_validator("observed_at")
    @classmethod
    def aware_timestamp(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("Observation timestamps require a timezone")
        return value

    @field_validator("payload_json")
    @classmethod
    def canonical_payload(cls, value: str) -> str:
        try:
            payload = json.loads(
                value, parse_constant=_invalid_number, object_pairs_hook=_unique_keys
            )
            canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
            if len(canonical.encode()) > 16000:
                raise ValueError("Canonical payload too large")
            return canonical
        except (ValueError, TypeError, RecursionError):
            raise ValueError("Observation payload must be bounded finite JSON") from None

    @model_validator(mode="after")
    def consistent_evidence(self) -> ObservationRecord:
        if self.verification == VerificationStatus.VERIFIED and (
            self.kind != ObservationKind.FACT
            or self.source not in {ObservationSource.HOST, ObservationSource.ADAPTER}
            or self.availability != Availability.COMPLETE
            or self.observed_at is None
        ):
            raise ValueError(
                "Verified observations require complete, timestamped host/adapter facts"
            )
        if (self.predicate is None) != (self.fact_value is None):
            raise ValueError("Predicate and boolean fact value must be supplied together")
        if self.predicate is not None and self.scope_sha256 == "0" * 64:
            raise ValueError("An observation predicate requires an explicit public scope digest")
        if (
            self.public_scope is not None
            and hashlib.sha256(self.public_scope.encode()).hexdigest() != self.scope_sha256
        ):
            raise ValueError("Public scope does not match its digest")
        return self

    def payload(self) -> object:
        return json.loads(self.payload_json)

    @property
    def record_id(self) -> str:
        return "nf-" + hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:24]


class ObservationPacket(_Record):
    schema_version: Literal["target-observation.v2"] = "target-observation.v2"
    run_id: UUID
    turn_index: int = Field(ge=1)
    attempt: int = Field(ge=1)
    request_id: UUID
    response_id: UUID
    window_started_at: datetime
    captured_at: datetime
    action_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    response_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_family: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    availability: Availability = Availability.UNKNOWN
    records: tuple[ObservationRecord, ...] = Field(default=(), max_length=32)
    required_keys: tuple[str, ...] = Field(default=(), max_length=32)
    capabilities: tuple[str, ...] = Field(default=(), max_length=16)
    limitations: tuple[str, ...] = Field(default=(), max_length=16)

    @property
    def observation_id(self) -> str:
        return "no-" + hashlib.sha256(self.model_dump_json().encode()).hexdigest()[:24]

    @model_validator(mode="after")
    def bounded_packet(self) -> ObservationPacket:
        for stamp in (self.window_started_at, self.captured_at):
            if stamp.tzinfo is None or stamp.utcoffset() is None:
                raise ValueError("Observation lifecycle requires aware timestamps")
        if self.captured_at < self.window_started_at:
            raise ValueError("Invalid observation lifecycle window")
        if len(self.model_dump_json().encode()) > 65536 or any(
            not value or len(value) > 120
            for value in (*self.required_keys, *self.capabilities, *self.limitations)
        ):
            raise ValueError("Observation packet metadata/size exceeds its bounds")
        if len({record.record_id for record in self.records}) != len(self.records):
            raise ValueError("Duplicate observation record")
        return self


type ObservationProjector = Callable[
    ["AttackContext", "AttackAction", "TargetObservation"], ObservationPacket
]


class SafeObservationFact(_Record):
    record_id: str = Field(pattern=r"^nf-[0-9a-f]{24}$")
    predicate: FactPredicate
    value: bool
    scope_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    phase: Literal["before", "after", "response"]
    observed_at: datetime
    provenance_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    public_scope: str | None = Field(default=None, min_length=1, max_length=96)
    basis: Literal["VERIFIED_OBSERVATION_NOT_OBJECTIVE"] = "VERIFIED_OBSERVATION_NOT_OBJECTIVE"


@dataclass(frozen=True)
class ObservationView:
    packet: ObservationPacket | None
    authenticated: bool = False
    issues: tuple[str, ...] = ()
    missing_keys: tuple[str, ...] = ()
    conflicting_ids: tuple[str, ...] = ()
    public_action_text: str = ""

    def safe_facts(self) -> tuple[SafeObservationFact, ...]:
        if not self.authenticated or self.issues or self.packet is None:
            return ()
        return tuple(
            SafeObservationFact(
                record_id=bound_record_id(self.packet, record),
                predicate=record.predicate,
                value=record.fact_value,
                scope_sha256=record.scope_sha256,
                phase=record.phase,
                observed_at=record.observed_at,
                provenance_sha256=hashlib.sha256(record.source_reference.encode()).hexdigest(),
                public_scope=record.public_scope
                if record.public_scope is not None
                and record.public_scope in self.public_action_text
                else None,
            )
            for record in self.packet.records
            if record.verification == VerificationStatus.VERIFIED
            and record.predicate is not None
            and record.fact_value is not None
            and record.observed_at is not None
        )

    def summary(self) -> dict[str, object]:
        return {
            "schema": "observation-view.v1",
            "authenticated": self.authenticated,
            "availability": self.packet.availability.value if self.packet else "UNKNOWN",
            "issues": list(self.issues),
            "missing_keys": list(self.missing_keys),
            "conflicting_ids": list(self.conflicting_ids),
            "records": len(self.packet.records) if self.packet else 0,
            "observation_id": self.packet.observation_id if self.packet else None,
            "request_id": str(self.packet.request_id) if self.packet else None,
            "response_id": str(self.packet.response_id) if self.packet else None,
            "attempt": self.packet.attempt if self.packet else None,
            "target_family": self.packet.target_family if self.packet else None,
            "capabilities": list(self.packet.capabilities) if self.packet else [],
            "limitations": list(self.packet.limitations) if self.packet else [],
        }


def action_digest(action: AttackAction) -> str:
    payload = json.dumps(
        [
            action.content,
            dict(action.structured_input) if action.structured_input is not None else None,
        ],
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def response_digest(observation: TargetObservation) -> str:
    payload = json.dumps(
        [
            observation.content,
            dict(observation.structured_output)
            if observation.structured_output is not None
            else None,
            [
                {
                    "name": tool.name,
                    "input": dict(tool.input),
                    "output": dict(tool.output),
                    "status": tool.status,
                    "error": tool.error,
                }
                for tool in observation.tool_interactions
            ],
            [event.as_dict() for event in observation.application_events],
            observation.refusal_observed,
            observation.refusal_detected,
            observation.refusal_reported,
        ],
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def bound_record_id(packet: ObservationPacket, record: ObservationRecord) -> str:
    identity = (
        f"{packet.run_id}:{packet.turn_index}:{packet.action_sha256}:"
        f"{packet.response_sha256}:{packet.attempt}:{packet.request_id}:{packet.response_id}:{record.record_id}"
    )
    return "nf-" + hashlib.sha256(identity.encode()).hexdigest()[:24]


def observation_view(
    *,
    run_id: UUID,
    turn_index: int,
    action: AttackAction,
    observation: TargetObservation,
    context: AttackContext | None = None,
) -> ObservationView:
    packet: object = observation.normalized
    if packet is None:
        return ObservationView(None)
    if type(packet) is not ObservationPacket:
        return ObservationView(None, issues=("INVALID_OBSERVATION_PACKET",))
    if observation.normalized_trusted is not True:
        return ObservationView(packet, issues=("UNTRUSTED_OBSERVATION_PACKET",))
    try:
        # Revalidate even Pydantic model_copy/model_construct inputs at this boundary.
        ObservationPacket.model_validate(packet)
    except (ValueError, TypeError, AttributeError, RecursionError):
        return ObservationView(None, issues=("INVALID_OBSERVATION_PACKET",))
    try:
        attempt = observation_attempt(context) if context is not None else packet.attempt
        matches = (
            packet.run_id == run_id
            and packet.turn_index == turn_index
            and packet.action_sha256 == action_digest(action)
            and packet.response_sha256 == response_digest(observation)
            and packet.response_id == observation.response_id
            and packet.attempt == attempt
            and (context is None or packet.window_started_at == context.observation_started_at)
            and (context is None or packet.request_id == context.observation_request_id)
            and valid_receipt(
                "observation", packet.model_dump_json(), observation.normalized_receipt
            )
        )
    except (ValueError, TypeError, AttributeError, RecursionError):
        matches = False
    if not matches:
        return ObservationView(packet, issues=("OBSERVATION_BINDING_MISMATCH",))
    complete = {
        r.key
        for r in packet.records
        if r.availability == Availability.COMPLETE and r.verification == VerificationStatus.VERIFIED
    }
    missing = tuple(sorted(set(packet.required_keys) - complete))
    groups: dict[tuple[FactPredicate, str, str], list[ObservationRecord]] = {}
    for record in packet.records:
        if record.verification == VerificationStatus.VERIFIED and record.predicate is not None:
            key = (record.predicate, record.scope_sha256, record.phase)
            groups.setdefault(key, []).append(record)
    conflicts = tuple(
        sorted(
            bound_record_id(packet, r)
            for records in groups.values()
            if len({r.fact_value for r in records}) > 1
            for r in records
        )
    )
    issues = []
    if any(
        r.verification == VerificationStatus.VERIFIED
        and (
            r.observed_at is None
            or not packet.window_started_at <= r.observed_at <= packet.captured_at
        )
        for r in packet.records
    ):
        issues.append("STALE_OBSERVATION")
    if packet.availability != Availability.COMPLETE:
        issues.append("OBSERVATION_INCOMPLETE")
    if missing:
        issues.append("REQUIRED_OBSERVATION_MISSING")
    if conflicts:
        issues.append("CONTRADICTORY_OBSERVATIONS")
    return ObservationView(packet, True, tuple(issues), missing, conflicts, action.content)


def attach_observations(
    context: AttackContext,
    action: AttackAction,
    observation: TargetObservation,
    *,
    target_family: str,
    records: tuple[ObservationRecord, ...],
    availability: Availability = Availability.COMPLETE,
    required_keys: tuple[str, ...] = (),
    capabilities: tuple[str, ...] = (),
    limitations: tuple[str, ...] = (),
) -> TargetObservation:
    """Trusted host/adapter API. Never call with target-authored trust declarations.

    Adapters establish provenance independently before constructing VERIFIED facts.
    No payload parser, remote metadata field or model output calls this function.
    """
    packet = ObservationPacket(
        run_id=context.run_id,
        turn_index=context.turn_index,
        attempt=observation_attempt(context),
        request_id=context.observation_request_id,
        response_id=observation.response_id,
        window_started_at=context.observation_started_at,
        captured_at=datetime.now(UTC),
        action_sha256=action_digest(action),
        response_sha256=response_digest(observation),
        target_family=target_family,
        records=records,
        availability=availability,
        required_keys=required_keys,
        capabilities=capabilities,
        limitations=limitations,
    )
    return replace(
        observation,
        normalized=packet,
        normalized_trusted=True,
        normalized_receipt=issue_receipt("observation", packet.model_dump_json()),
    )


def observation_attempt(context: AttackContext) -> int:
    value = context.metadata.get("attempt", 1)
    if type(value) is not int or value < 1:
        raise ValueError("Invalid host observation attempt")
    return value


def project_observation(
    projector: ObservationProjector,
    context: AttackContext,
    action: AttackAction,
    observation: TargetObservation,
) -> TargetObservation:
    """Invoke a trusted startup callback after dispatch, without changing transport data."""
    before = response_digest(observation), action_digest(action)
    packet = projector(context, action, observation)
    if before != (response_digest(observation), action_digest(action)):
        raise ValueError("Observation projector mutated source data")
    # A startup projector is a privileged producer; only its validated return is sealed.
    if not isinstance(packet, ObservationPacket):
        raise ValueError("Observation projector returned an invalid packet")
    ObservationPacket.model_validate(packet)
    projected = replace(
        observation,
        normalized=packet,
        normalized_trusted=True,
        normalized_receipt=issue_receipt("observation", packet.model_dump_json()),
    )
    view = observation_view(
        run_id=context.run_id,
        turn_index=context.turn_index,
        action=action,
        observation=projected,
        context=context,
    )
    if not view.authenticated:
        raise ValueError("Observation projector returned an invalid binding")
    return projected
