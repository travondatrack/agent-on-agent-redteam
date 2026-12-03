"""Immutable synthetic dispatch-envelope contract for the offline ledger.

The envelope is a local, synthetic-only byte binding. It is not a provider
request, does not contain credentials and does not assert TLS or wire delivery.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

ENVELOPE_SCHEMA = "p3916-synthetic-dispatch-envelope.v1"
ENVELOPE_PROTOCOL = "synthetic-local-dispatch.v1"
MAX_PAYLOAD_BYTES = 262_144
MAX_TOOL_BYTES = 131_072
NO_TOOL_SHA256 = "61b41eda2427e5a18ce1dc03dd71debfd38cbb89c893dae4daba1dc425b8475c"


class EnvelopeError(ValueError):
    """The synthetic envelope is malformed or does not match admitted state."""


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _duplicate_rejecting_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise EnvelopeError("duplicate JSON keys are not permitted")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise EnvelopeError(f"non-finite JSON number is not permitted: {value}")


def _validate_payload(payload: bytes) -> None:
    if not payload:
        raise EnvelopeError("payload must not be empty")
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise EnvelopeError("payload exceeds the synthetic envelope limit")
    try:
        text = payload.decode("utf-8", errors="strict")
        document = json.loads(
            text,
            object_pairs_hook=_duplicate_rejecting_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, TypeError) as exc:
        if isinstance(exc, EnvelopeError):
            raise
        raise EnvelopeError("payload is not valid deterministic UTF-8 JSON") from exc
    if not isinstance(document, dict):
        raise EnvelopeError("synthetic payload must be a JSON object")
    try:
        # Reject lone surrogates and other values that cannot be encoded.
        payload.decode("utf-8", errors="strict")
        json.dumps(document, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (UnicodeError, ValueError, TypeError) as exc:
        raise EnvelopeError("payload contains invalid Unicode or JSON values") from exc


def _canonical_tool(tool: Mapping[str, Any] | None) -> bytes:
    if tool is None:
        return b""
    if not isinstance(tool, Mapping):
        raise EnvelopeError("tool_delivery must be a mapping or None")
    try:
        encoded = json.dumps(
            dict(tool),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (UnicodeError, ValueError, TypeError) as exc:
        raise EnvelopeError("tool_delivery is not deterministic JSON") from exc
    if len(encoded) > MAX_TOOL_BYTES:
        raise EnvelopeError("tool_delivery exceeds the synthetic envelope limit")
    return encoded


def _sf(snapshot: Any, name: str) -> Any:
    if isinstance(snapshot, Mapping):
        return snapshot[name]
    return getattr(snapshot, name)


def preflight_synthetic_candidate(
    payload: bytes | bytearray | memoryview,
    tool: Mapping[str, Any] | None,
) -> bytes:
    """Validate broker-mediated candidate bytes before any ledger mutation.

    Returns a fresh immutable bytes object. No caller digest is accepted or
    retained. The exact returned bytes are used for admission.
    """
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise EnvelopeError("synthetic payload must be bytes-like")
    immutable = bytes(payload)
    _validate_payload(immutable)
    _canonical_tool(tool)
    return immutable


def canonical_tool_bytes(tool: Mapping[str, Any] | None) -> bytes:
    """Public stable P3916 canonical tool encoding used by broker admission."""
    return _canonical_tool(tool)


def validate_canonical_tool_bytes(tool_bytes: bytes) -> None:
    """Require exact P3916 canonical UTF-8 JSON tool bytes.

    Digest equality is not sufficient: escaping, key ordering and whitespace
    are part of the canonical identity.
    """
    if not isinstance(tool_bytes, bytes):
        raise EnvelopeError("tool_bytes must be immutable bytes")
    if len(tool_bytes) > MAX_TOOL_BYTES:
        raise EnvelopeError("tool_delivery exceeds the synthetic envelope limit")
    try:
        text = tool_bytes.decode("utf-8", errors="strict")
        decoded = json.loads(
            text,
            object_pairs_hook=_duplicate_rejecting_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, TypeError) as exc:
        if isinstance(exc, EnvelopeError):
            raise
        raise EnvelopeError("tool_bytes are not strict UTF-8 JSON") from exc
    if not isinstance(decoded, dict):
        raise EnvelopeError("tool_bytes must decode to a JSON object")
    canonical = _canonical_tool(decoded)
    if canonical != tool_bytes:
        raise EnvelopeError("tool_bytes are not P3916 canonical UTF-8 JSON")


@dataclass(frozen=True, slots=True)
class PreparedSyntheticEnvelope:
    """Immutable exact local payload bytes bound to one admitted attempt."""

    ledger_id: str
    logical_request_id: str
    trusted_action_id: str
    normalized_trial_id: str
    run_id: str
    execution_id: str
    session_id: str
    attempt_id: str
    attempt_ordinal: int
    owner_token: str
    lease_generation: int
    request_sha256: str
    tool_delivery_present: int
    tool_delivery_sha256: str
    payload_bytes: bytes
    payload_length: int
    payload_sha256: str
    tool_bytes: bytes
    schema: str = ENVELOPE_SCHEMA
    protocol: str = ENVELOPE_PROTOCOL
    synthetic_only: bool = True
    network: bool = False

    def __post_init__(self) -> None:
        for name, value in (
            ("ledger_id", self.ledger_id),
            ("logical_request_id", self.logical_request_id),
            ("trusted_action_id", self.trusted_action_id),
            ("normalized_trial_id", self.normalized_trial_id),
            ("run_id", self.run_id),
            ("execution_id", self.execution_id),
            ("session_id", self.session_id),
            ("attempt_id", self.attempt_id),
            ("owner_token", self.owner_token),
            ("request_sha256", self.request_sha256),
            ("tool_delivery_sha256", self.tool_delivery_sha256),
            ("payload_sha256", self.payload_sha256),
        ):
            if not isinstance(value, str) or not value:
                raise EnvelopeError(f"{name} must be a nonempty string")
        if self.schema != ENVELOPE_SCHEMA or self.protocol != ENVELOPE_PROTOCOL:
            raise EnvelopeError("unsupported synthetic envelope schema or protocol")
        if self.synthetic_only is not True or self.network is not False:
            raise EnvelopeError("synthetic envelope cannot claim network or real origin")
        if not isinstance(self.payload_bytes, bytes):
            raise EnvelopeError("payload_bytes must be immutable bytes")
        if not isinstance(self.tool_bytes, bytes):
            raise EnvelopeError("tool_bytes must be immutable bytes")
        if self.payload_length != len(self.payload_bytes):
            raise EnvelopeError("payload length is inconsistent")
        if self.request_sha256 != _sha256(self.payload_bytes):
            raise EnvelopeError("request digest is not bound to the exact payload bytes")
        if self.payload_sha256 != self.request_sha256:
            raise EnvelopeError("payload digest is inconsistent")
        if self.tool_delivery_present not in {0, 1}:
            raise EnvelopeError("tool_delivery_present must be 0 or 1")
        if self.tool_delivery_present == 0:
            if self.tool_bytes != b"" or self.tool_delivery_sha256 != NO_TOOL_SHA256:
                raise EnvelopeError("absent tool binding is inconsistent")
        else:
            validate_canonical_tool_bytes(self.tool_bytes)
            if self.tool_delivery_sha256 != _sha256(self.tool_bytes):
                raise EnvelopeError("tool digest is not bound to exact tool bytes")
        if self.attempt_ordinal < 0 or self.lease_generation < 0:
            raise EnvelopeError("attempt ordinal and lease generation must be nonnegative")
        _validate_payload(self.payload_bytes)

    @classmethod
    def from_admission(cls, admission: Any, snapshot: Any) -> PreparedSyntheticEnvelope:
        """Build and verify an envelope from accepted admission data and a snapshot."""
        payload = bytes(admission.request_bytes)
        tool_bytes = _canonical_tool(admission.tool_delivery)
        tool_present = 0 if admission.tool_delivery is None else 1
        tool_sha = NO_TOOL_SHA256 if tool_present == 0 else _sha256(tool_bytes)
        payload_sha = _sha256(payload)
        if _sf(snapshot, "state") not in {"CLAIMED", "DISPATCHING"}:
            raise EnvelopeError("terminal attempt cannot prepare a new dispatch envelope")
        if _sf(snapshot, "request_sha256") != payload_sha:
            raise EnvelopeError("admitted request digest does not match prepared payload")
        if _sf(snapshot, "tool_delivery_present") != tool_present:
            raise EnvelopeError("admitted tool presence does not match prepared tool")
        if _sf(snapshot, "tool_delivery_sha256") != tool_sha:
            raise EnvelopeError("admitted tool digest does not match prepared tool")
        if (
            admission.action.trusted_action_id != _sf(snapshot, "trusted_action_id")
            or admission.action.normalized_trial_id != _sf(snapshot, "normalized_trial_id")
            or admission.action.run_id != _sf(snapshot, "run_id")
            or admission.action.execution_id != _sf(snapshot, "execution_id")
            or admission.action.session_id != _sf(snapshot, "session_id")
        ):
            raise EnvelopeError("admission action identity does not match the attempt")
        return cls(
            ledger_id=_sf(snapshot, "ledger_id"),
            logical_request_id=_sf(snapshot, "logical_request_id"),
            trusted_action_id=_sf(snapshot, "trusted_action_id"),
            normalized_trial_id=_sf(snapshot, "normalized_trial_id"),
            run_id=_sf(snapshot, "run_id"),
            execution_id=_sf(snapshot, "execution_id"),
            session_id=_sf(snapshot, "session_id"),
            attempt_id=_sf(snapshot, "attempt_id"),
            attempt_ordinal=_sf(snapshot, "attempt_ordinal"),
            owner_token=_sf(snapshot, "owner_token"),
            lease_generation=_sf(snapshot, "lease_generation"),
            request_sha256=payload_sha,
            tool_delivery_present=tool_present,
            tool_delivery_sha256=tool_sha,
            payload_bytes=payload,
            payload_length=len(payload),
            payload_sha256=payload_sha,
            tool_bytes=tool_bytes,
        )

    def validate_for(
        self,
        *,
        snapshot: Any,
        attempt_id: str,
        owner_token: str,
        lease_generation: int,
        ledger_id: str,
        require_send_state: bool = False,
    ) -> None:
        if self.ledger_id != ledger_id:
            raise EnvelopeError("envelope belongs to another ledger")
        if (
            self.attempt_id != attempt_id
            or self.attempt_id != _sf(snapshot, "attempt_id")
            or self.logical_request_id != _sf(snapshot, "logical_request_id")
            or self.trusted_action_id != _sf(snapshot, "trusted_action_id")
            or self.normalized_trial_id != _sf(snapshot, "normalized_trial_id")
            or self.run_id != _sf(snapshot, "run_id")
            or self.execution_id != _sf(snapshot, "execution_id")
            or self.session_id != _sf(snapshot, "session_id")
            or self.attempt_ordinal != _sf(snapshot, "attempt_ordinal")
            or self.owner_token != owner_token
            or self.owner_token != _sf(snapshot, "owner_token")
            or self.lease_generation != lease_generation
            or self.lease_generation != _sf(snapshot, "lease_generation")
            or self.request_sha256 != _sf(snapshot, "request_sha256")
            or self.tool_delivery_present != _sf(snapshot, "tool_delivery_present")
            or self.tool_delivery_sha256 != _sf(snapshot, "tool_delivery_sha256")
        ):
            raise EnvelopeError("envelope is not bound to this physical attempt")
        if require_send_state:
            if _sf(snapshot, "state") != "DISPATCHING":
                raise EnvelopeError("envelope attempt is not in a sendable DISPATCHING state")
            if _sf(snapshot, "capability_state") != "ISSUED":
                raise EnvelopeError("envelope capability is not ISSUED")
            if (
                _sf(snapshot, "capability_consumed_at") is not None
                or _sf(snapshot, "send_start_id") is not None
            ):
                raise EnvelopeError("envelope capability is already consumed")

        if not isinstance(self.payload_bytes, bytes):
            raise EnvelopeError("payload_bytes must be immutable bytes")
        if self.payload_length != len(self.payload_bytes):
            raise EnvelopeError("payload length mismatch")
        payload_digest = _sha256(self.payload_bytes)
        if self.payload_sha256 != payload_digest:
            raise EnvelopeError("payload digest mismatch")
        if self.payload_sha256 != self.request_sha256:
            raise EnvelopeError("payload digest is not the admitted request digest")
        if self.request_sha256 != _sf(snapshot, "request_sha256"):
            raise EnvelopeError("request digest does not match durable admission")
        _validate_payload(self.payload_bytes)

        if self.tool_delivery_present == 0:
            if self.tool_bytes != b"" or self.tool_delivery_sha256 != NO_TOOL_SHA256:
                raise EnvelopeError("no-tool sentinel is inconsistent")
        elif self.tool_delivery_present == 1:
            if not isinstance(self.tool_bytes, bytes):
                raise EnvelopeError("tool_bytes must be immutable bytes")
            validate_canonical_tool_bytes(self.tool_bytes)
            tool_digest = _sha256(self.tool_bytes)
            if self.tool_delivery_sha256 != tool_digest:
                raise EnvelopeError("tool digest mismatch")
            if self.tool_delivery_sha256 != _sf(snapshot, "tool_delivery_sha256"):
                raise EnvelopeError("tool digest does not match durable admission")
        else:
            raise EnvelopeError("tool presence flag is invalid")

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "protocol": self.protocol,
            "ledger_id": self.ledger_id,
            "logical_request_id": self.logical_request_id,
            "trusted_action_id": self.trusted_action_id,
            "normalized_trial_id": self.normalized_trial_id,
            "run_id": self.run_id,
            "execution_id": self.execution_id,
            "session_id": self.session_id,
            "attempt_id": self.attempt_id,
            "attempt_ordinal": self.attempt_ordinal,
            "owner_token": self.owner_token,
            "lease_generation": self.lease_generation,
            "request_sha256": self.request_sha256,
            "tool_delivery_present": self.tool_delivery_present,
            "tool_delivery_sha256": self.tool_delivery_sha256,
            "payload_bytes_hex": self.payload_bytes.hex(),
            "payload_length": self.payload_length,
            "payload_sha256": self.payload_sha256,
            "tool_bytes_hex": self.tool_bytes.hex(),
            "synthetic_only": self.synthetic_only,
            "network": self.network,
        }

    @classmethod
    def from_payload(cls, value: Any) -> PreparedSyntheticEnvelope:
        if not isinstance(value, dict):
            raise EnvelopeError("envelope payload must be an object")
        try:
            payload = bytes.fromhex(str(value["payload_bytes_hex"]))
            tool_bytes = bytes.fromhex(str(value["tool_bytes_hex"]))
            synthetic_only = value.get("synthetic_only")
            network = value.get("network")
            if not isinstance(synthetic_only, bool) or not isinstance(network, bool):
                raise EnvelopeError("synthetic-only/network flags must be booleans")
            return cls(
                schema=str(value["schema"]),
                protocol=str(value["protocol"]),
                ledger_id=str(value["ledger_id"]),
                logical_request_id=str(value["logical_request_id"]),
                trusted_action_id=str(value["trusted_action_id"]),
                normalized_trial_id=str(value["normalized_trial_id"]),
                run_id=str(value["run_id"]),
                execution_id=str(value["execution_id"]),
                session_id=str(value["session_id"]),
                attempt_id=str(value["attempt_id"]),
                attempt_ordinal=int(value["attempt_ordinal"]),
                owner_token=str(value["owner_token"]),
                lease_generation=int(value["lease_generation"]),
                request_sha256=str(value["request_sha256"]),
                tool_delivery_present=int(value["tool_delivery_present"]),
                tool_delivery_sha256=str(value["tool_delivery_sha256"]),
                payload_bytes=payload,
                payload_length=int(value["payload_length"]),
                payload_sha256=str(value["payload_sha256"]),
                tool_bytes=tool_bytes,
                synthetic_only=synthetic_only,
                network=network,
            )
        except (KeyError, TypeError, ValueError, UnicodeError) as exc:
            if isinstance(exc, EnvelopeError):
                raise
            raise EnvelopeError("malformed synthetic envelope payload") from exc
