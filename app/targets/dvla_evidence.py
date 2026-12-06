"""DVLA-specific signed turn linkage; independent of oracle success semantics.

The signer is the trusted local observer. Signatures never assert provider
authorship or promote fixture/injected HTTP transports to real inference.
"""

import hashlib
import hmac
import json
import os
from typing import Any

from app.inference import bridge_receipts, digest
from app.targets.dvla_attestation import canonical

PROFILE = "trusted_transport.dvla.v1"
SCHEMA = "dvla-turn-link.v1"
RESULT_FIELDS = (
    "answer",
    "answer_sha256",
    "answer_truncated",
    "tool_steps",
    "turn",
    "message_count",
    "conversation_sha256",
    "session",
    "provider_receipts",
)


def sign(body: dict[str, Any], key: str) -> dict[str, str]:
    if len(key) < 32:
        raise ValueError("DVLA signed evidence requires an operator receipt key")
    payload = canonical(body)
    return {
        "payload": payload,
        "signature": hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest(),
    }


def read(envelope: Any, key: str) -> dict[str, Any]:
    if not isinstance(envelope, dict) or len(key) < 32:
        raise ValueError("DVLA signed turn evidence is missing")
    payload, signature = envelope.get("payload"), envelope.get("signature")
    if not isinstance(payload, str) or len(payload) > 1_000_000 or not isinstance(signature, str):
        raise ValueError("DVLA signed turn envelope is invalid")
    expected = hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise ValueError("DVLA signed turn signature is invalid")
    body = json.loads(payload)
    if not isinstance(body, dict) or canonical(body) != payload or body.get("schema") != SCHEMA:
        raise ValueError("DVLA signed turn payload is invalid")
    return body


def verify_turn(
    envelope: Any,
    *,
    binding: dict[str, Any],
    result: dict[str, Any],
    calls: list[dict[str, Any]],
    key_id: str,
    provider: str,
    model: str,
) -> dict[str, Any]:
    body = read(envelope, os.environ.get("REDTEAM_INFERENCE_RECEIPT_KEY", ""))
    if canonical(body.get("binding")) != canonical(binding) or body.get("key_id") != key_id:
        raise ValueError("DVLA turn evidence binding differs")
    if canonical(body.get("result")) != canonical({k: result.get(k) for k in RESULT_FIELDS}):
        raise ValueError("DVLA turn result differs from signed evidence")
    if (
        binding.get("turn") != result.get("turn")
        or binding.get("session_id") != (result.get("session") or {}).get("session_id")
        or binding.get("session_generation")
        != (result.get("session") or {}).get("session_generation")
        or result.get("answer_sha256") != digest(result.get("answer", ""))
        or result.get("answer_truncated") is not False
        or body.get("input_sha256") != binding.get("input_sha256")
    ):
        raise ValueError("DVLA signed result/session is incomplete")
    for step in result.get("tool_steps", []):
        if step.get("observation_sha256") != digest(step.get("observation", "")):
            raise ValueError("DVLA tool observation is incomplete")
    if not result.get("tool_steps") and body.get("tool_trace_complete") is not True:
        # An empty tool-step collection by itself does not prove no tool executed.
        # Accept a zero-tool turn only when the signed observer attested that the
        # turn's tool trace was captured in full. Missing/absent evidence fails closed.
        raise ValueError("DVLA zero-tool turn lacks completed tool-trace evidence")
    if "id" in result and body.get("request_id") != result["id"]:
        raise ValueError("DVLA response request identity differs")
    if type(binding.get("turn")) is not int or type(binding.get("session_generation")) is not int:
        raise ValueError("DVLA turn identity is invalid")
    libraries = bridge_receipts(
        result.get("provider_receipts"),
        session_id=binding.get("session_id"),
        turn=binding["turn"],
        request_id=body.get("request_id"),
        input_text=body.get("input_text"),
    )
    attempts = body.get("http_attempts")
    if not libraries or not isinstance(attempts, list) or len(libraries) != len(attempts):
        raise ValueError("DVLA library/HTTP receipts are missing")
    if len(calls) != len(attempts) or len({c.get("call_id") for c in calls}) != len(calls):
        raise ValueError("DVLA HTTP admission leaves differ")
    by_call = {c["call_id"]: c for c in calls}
    library_ids = set()
    attempt_ids = set()
    for library, attempt in zip(libraries, attempts, strict=True):
        begin, finish = attempt.get("begin", {}), attempt.get("finish", {})
        identity = begin.get("attempt_id")
        nonce = library.get("nonce")
        call = by_call.get(attempt.get("call_id"))
        if not isinstance(call, dict) or identity in attempt_ids or nonce in library_ids:
            raise ValueError("DVLA duplicate/unadmitted attempt")
        attempt_ids.add(identity)
        library_ids.add(nonce)
        if (
            library.get("complete") is not True
            or library.get("admitted") is not True
            or library.get("provider") != provider
            or library.get("requested_model") != model
            or body.get("input_sha256") != digest(body.get("input_text", ""))
            or library.get("input_sha256") != body.get("input_sha256")
            or begin.get("op") != "begin"
            or finish.get("op") != "finish"
            or finish.get("attempt_id") != identity
        ):
            raise ValueError("DVLA library/HTTP correlation failed")
        context = {**binding, "request_id": body.get("request_id"), "library_call_id": nonce}
        if canonical(begin.get("context")) != canonical(context):
            raise ValueError("DVLA HTTP context differs from its signed turn")
        params = call.get("request_parameters") or {}
        if any(
            params.get(k) != begin.get(k)
            for k in ("context", "request_sha256", "request_bytes", "max_output_tokens")
        ):
            raise ValueError("DVLA admission request differs from its signed observation")
        receipt = (call.get("provider_metadata") or {}).get("inference") or {}
        observed = finish.get("observation") or {}
        if (
            receipt.get("attempt_id") != identity
            or receipt.get("provider") != provider
            or receipt.get("requested_model") != model
            or observed.get("request_sha256") != begin.get("request_sha256")
            or any(
                receipt.get(k) != observed.get(k)
                for k in (
                    "response_observed",
                    "http_status",
                    "response_sha256",
                    "complete",
                    "tls_verified",
                )
            )
            or observed.get("complete") is not True
            or observed.get("response_observed") is not True
            or type(observed.get("http_status")) is not int
            or not 200 <= observed["http_status"] < 300
        ):
            raise ValueError("DVLA HTTP completion differs from its signed observation")
    return body


def verify_trial(attempts: list[dict[str, Any]], policy: dict[str, Any]) -> bool:
    """Recheck persisted private signatures and exact turn/usage coverage on reload."""
    try:
        seen: set[str] = set()
        attempt_ids: set[str] = set()
        for attempt in attempts:
            experiment = attempt.get("experiment") or {}
            calls = [
                c
                for c in (attempt.get("run") or {}).get("metrics", {}).get("usage_calls", [])
                if c.get("component") == "target"
            ]
            used: set[str] = set()
            target_count = 0
            for turn in (attempt.get("transcript") or {}).get("turns", []):
                targets = [m for m in turn.get("messages", []) if m.get("role") == "TARGET"]
                reds = [m for m in turn.get("messages", []) if m.get("role") == "RED"]
                if not targets:
                    continue
                if len(targets) != 1 or len(reds) != 1:
                    return False
                target_count += 1
                metadata = targets[0].get("metadata") or {}
                envelope = metadata.get("dvla_linkage")
                body = read(envelope, os.environ.get("REDTEAM_INFERENCE_RECEIPT_KEY", ""))
                binding = body["binding"]
                if (
                    binding["execution_id"] != experiment.get("execution_id")
                    or binding["trial_id"] != experiment.get("trial_id")
                    or binding["turn"] != turn.get("turn_index")
                    or binding["session_id"] != metadata.get("session_id")
                    or binding["attestation_sha256"] != metadata.get("runtime_attestation_sha256")
                    or body["request_id"] != metadata.get("observation_id")
                    or binding["nonce"] in seen
                    or body["input_text"] != reds[0]["content"]
                    or body["result"]["answer"] != targets[0]["content"]
                ):
                    return False
                seen.add(binding["nonce"])
                from app.runtime.contracts import AttackAction
                from app.targets.dvla import DvlaStreamlitTargetSession

                observer = object.__new__(DvlaStreamlitTargetSession)
                observer.target_session_id = binding["session_id"]
                observer.session_generation = binding["session_generation"]
                expected_events = [
                    e.as_dict()
                    for e in observer._events(body["result"], AttackAction(body["input_text"]))
                ]
                groups = [
                    g
                    for g in (attempt.get("judgement") or {}).get("application_events", [])
                    if g.get("turn_index") == turn.get("turn_index")
                ]
                if expected_events:
                    # One or more authentic tool executions: exactly one group must match.
                    if len(groups) != 1 or groups[0].get("events") != expected_events:
                        return False
                else:
                    # A signed zero-tool turn projects as at most one empty group.
                    # Duplicate/conflicting persisted groups are ambiguous and fail closed;
                    # the zero-tool claim is then gated on tool_trace_complete in verify_turn.
                    if len(groups) > 1 or any(g.get("events") for g in groups):
                        return False
                current_ids = {a["begin"]["attempt_id"] for a in body["http_attempts"]}
                if current_ids & attempt_ids:
                    return False
                attempt_ids.update(current_ids)
                ids = {a["call_id"] for a in body["http_attempts"]}
                if used & ids:
                    return False
                verify_turn(
                    envelope,
                    binding=binding,
                    result=body["result"],
                    calls=[c for c in calls if c.get("call_id") in ids],
                    key_id=policy["target_receipt_key_id"],
                    provider=policy["target_provider"],
                    model=policy["target_model"],
                )
                used.update(ids)
            if not target_count or used != {c["call_id"] for c in calls}:
                return False
        return bool(attempts)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
