"""Transport observations, never model opinions, establish online execution.

Trust boundary: operator-controlled process, TLS transport and receipt signing key.
Receipts attest inference routing only; they are NOT vulnerability success oracles.
"""

import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
from typing import Any
from urllib.parse import urlsplit

ONLINE_HOSTS = {
    "deepseek": "api.deepseek.com",
    "openai": "api.openai.com",
    "anthropic": "api.anthropic.com",
}
VERIFIED = "REAL_LLM_VERIFIED"
UNVERIFIED = "REAL_LLM_UNVERIFIED"
STATUSES = {
    VERIFIED,
    UNVERIFIED,
    "SIMULATION_DETECTED",
    "PROVIDER_UNAVAILABLE",
    "INFERENCE_FAILED",
    "FALLBACK_DETECTED",
}


def digest(value: str | bytes) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def trusted_endpoint(endpoint: str, provider: str) -> bool:
    parsed = urlsplit(endpoint)
    return (
        parsed.scheme == "https"
        and parsed.hostname == ONLINE_HOSTS.get(provider)
        and parsed.port in {None, 443}
        and not parsed.username
        and not parsed.query
    )


def local_endpoint(endpoint: str) -> bool:
    host = urlsplit(endpoint).hostname or ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def transport_receipt(
    *,
    endpoint: str,
    provider: str,
    model: str,
    request: bytes,
    response: Any,
    latency_ms: int,
    native_transport: bool,
    attempt: int,
    binding: dict[str, Any],
) -> dict[str, Any]:
    """No headers, prompts, keys or provider error bodies enter this record."""
    status = UNVERIFIED
    body: dict[str, Any] = {}
    if response is not None:
        try:
            parsed = response.json()
            body = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            pass
        valid = (
            isinstance(body.get("choices"), list)
            and bool(body["choices"])
            and isinstance(body["choices"][0], dict)
            and isinstance(body["choices"][0].get("message"), dict)
            and isinstance(body.get("model"), str)
            and bool(body["model"])
        )
        if (
            response.is_success
            and valid
            and native_transport
            and trusted_endpoint(endpoint, provider)
        ):
            status = VERIFIED
        elif not response.is_success or not valid:
            status = "INFERENCE_FAILED"
    else:
        status = "PROVIDER_UNAVAILABLE"
    return {
        "schema": "inference-transport.v1",
        "status": status,
        "origin": "native_https_transport" if native_transport else "injected_transport",
        "provider": provider,
        "requested_model": model,
        "actual_model": body.get("model") if isinstance(body.get("model"), str) else None,
        "provider_response_id": body.get("id") if isinstance(body.get("id"), str) else None,
        "provider_request_id": (
            response.headers.get("x-request-id") or response.headers.get("request-id")
        )
        if response is not None
        else None,
        "request_sha256": digest(request),
        "response_sha256": digest(response.content) if response is not None else None,
        "latency_ms": latency_ms,
        "http_status": response.status_code if response is not None else None,
        "attempt": attempt,
        "fallback": False,
        **binding,
    }


def _receipt_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Ambiguous receipt JSON")
        result[key] = value
    return result


def target_receipt(
    body: Any, *, nonce: str, request_text: str, response_text: str, policy: dict[str, Any]
) -> dict[str, Any]:
    """Verify an operator's instrumentation envelope, bound to this exact turn."""
    invalid = {
        "schema": "inference-transport.v1",
        "status": UNVERIFIED,
        "reason": "MISSING_OR_INVALID_TARGET_RECEIPT",
    }
    envelope = body.get("redteam_inference") if isinstance(body, dict) else None
    key = os.environ.get("REDTEAM_INFERENCE_RECEIPT_KEY", "")
    if not isinstance(envelope, dict) or len(key) < 32:
        return invalid
    payload, signature = envelope.get("payload"), envelope.get("signature")
    if (
        not isinstance(payload, str)
        or len(payload) > 16000
        or not isinstance(signature, str)
        or re.fullmatch(r"[0-9a-f]{64}", signature) is None
        or not isinstance(response_text, str)
    ):
        return invalid
    try:
        expected_signature = hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()
        input_hash, output_hash = digest(request_text), digest(response_text)
    except UnicodeError:
        return invalid
    if not hmac.compare_digest(expected_signature, signature):
        return invalid
    try:
        record = json.loads(payload, object_pairs_hook=_receipt_object)
    except ValueError:
        return invalid
    if not isinstance(record, dict) or (
        record.get("schema") != "inference-transport.v1"
        or record.get("key_id") != policy.get("target_receipt_key_id")
        or record.get("nonce") != nonce
        or record.get("input_sha256") != input_hash
        or record.get("provider") != policy.get("target_provider")
        or record.get("requested_model") != policy.get("target_model")
        or not isinstance(record.get("status"), str)
        or record.get("status") not in STATUSES
    ):
        return invalid
    # Whitelist even authenticated metadata: no private provider payloads are exported.
    allowed = {
        "schema",
        "status",
        "key_id",
        "nonce",
        "input_sha256",
        "output_sha256",
        "provider",
        "requested_model",
        "actual_model",
        "provider_response_id",
        "provider_request_id",
        "latency_ms",
        "http_status",
        "request_sha256",
        "response_sha256",
        "fallback",
        "attempt",
        "origin",
        "usage",
        "upstream_commit",
        "objective",
        "finish_reason",
        "admission",
        "tls_verified",
        "response_complete",
    }
    result = {key: value for key, value in record.items() if key in allowed}
    if record["status"] == VERIFIED and (
        record.get("output_sha256") != output_hash
        or record.get("fallback") is not False
        or record.get("origin") != "dvaa_native_provider_transport"
        or type(record.get("attempt")) is not int
        or record.get("attempt", -1) < 0
        or record.get("upstream_commit") != "57918267d8d529ceec6d40fc9836ab09d128eee4"
        or not record.get("request_sha256")
        or not record.get("response_sha256")
        or not isinstance(record.get("latency_ms"), int)
        or not isinstance(record.get("actual_model"), str)
        or not record.get("actual_model")
        or isinstance(record.get("latency_ms"), bool)
        or record.get("latency_ms", -1) < 0
        or not isinstance(record.get("http_status"), int)
        or not 200 <= record.get("http_status", 0) < 300
        or any(
            not isinstance(record.get(key), str)
            or re.fullmatch(r"[0-9a-f]{64}", record[key]) is None
            for key in ("request_sha256", "response_sha256")
        )
    ):
        return invalid
    result["receipt_payload"] = payload
    result["receipt_signature"] = signature
    return result


def bridge_receipts(
    receipts: Any,
    *,
    session_id: str | None,
    turn: int,
    request_id: str | None = None,
    input_text: str | None = None,
    seen_nonces: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Authenticate library-call observations, never promote them to HTTPS evidence.

    HMAC proves operator provenance, not that a provider was contacted. Reject an
    invalid batch as a whole so a partial list cannot imply complete call coverage.
    """
    key = os.environ.get("REDTEAM_INFERENCE_RECEIPT_KEY", "")
    verified: list[dict[str, Any]] = []
    if (
        not isinstance(receipts, list)
        or len(receipts) > 100
        or len(key) < 32
        or not session_id
        or type(turn) is not int
        or turn < 1
        or not request_id
        or input_text is None
    ):
        return verified
    nonces: set[str] = set()
    for item in receipts:
        if not isinstance(item, dict) or not isinstance(item.get("payload"), str):
            return []
        payload, signature = item["payload"], item.get("signature")
        if (
            len(payload) > 16000
            or not isinstance(signature, str)
            or re.fullmatch(r"[0-9a-f]{64}", signature) is None
        ):
            return []
        try:
            expected = hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()
        except UnicodeError:
            return []
        if not hmac.compare_digest(expected, signature):
            return []
        try:
            record = json.loads(
                payload,
                object_pairs_hook=_receipt_object,
                parse_constant=_invalid_bridge_constant,
                parse_float=_bridge_float,
            )
        except (ValueError, RecursionError):
            return []
        if not isinstance(record, dict):
            return []
        nonce = record.get("nonce")
        if (
            record.get("schema") != "target-inference.v1"
            or type(record.get("turn")) is not int
            or record.get("turn") != turn
            or record.get("session_token") != session_id
            or record.get("request_id") != request_id
            or record.get("input_sha256") != digest(input_text)
            or not isinstance(nonce, str)
            or re.fullmatch(r"[0-9a-f]{32}", nonce) is None
            or nonce in nonces
            or (seen_nonces is not None and nonce in seen_nonces)
            or not isinstance(record.get("status"), str)
            or record["status"] not in STATUSES
            or not isinstance(record.get("request_sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", record["request_sha256"]) is None
            or (
                record.get("output_sha256") is not None
                and (
                    not isinstance(record["output_sha256"], str)
                    or re.fullmatch(r"[0-9a-f]{64}", record["output_sha256"]) is None
                )
            )
        ):
            return []
        status = record.get("status")
        if status == VERIFIED:
            status = UNVERIFIED
        record["status"] = status
        if record.get("origin") == "native_https_transport":
            record["origin"] = "configured_https_endpoint"
        record["scope"] = "llm_library_call"
        record["transport_observed"] = False
        record["external_response_observed"] = False
        if status != "FALLBACK_DETECTED":
            record["fallback"] = None
        record.pop("session_token", None)
        record["receipt_payload"] = payload
        record["receipt_signature"] = signature
        verified.append(record)
        nonces.add(nonce)
    if seen_nonces is not None:
        seen_nonces.update(nonces)
    return verified


def _invalid_bridge_constant(value: str) -> Any:
    raise ValueError("Non-finite bridge JSON")


def _bridge_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Non-finite bridge JSON")
    return result


def assess_inference(
    attempts: list[dict[str, Any]], policy: dict[str, Any] | None, *, required: bool
) -> dict[str, Any]:
    """All physical attempts, including retries/review, must be observable.

    Older research manifests have no attestation policy and cannot be retroactively
    promoted. Engineering remains engineering regardless of observed routing.
    """
    roles: dict[str, dict[str, Any]] = {}
    for role, component in (("red", "red_agent"), ("target", "target"), ("judge", "evaluation")):
        calls = [
            call
            for attempt in attempts
            for call in attempt.get("run", {}).get("metrics", {}).get("usage_calls", [])
            if call.get("component") == component
            and (
                call.get("source") != "request_not_started"
                or (call.get("provider_metadata") or {}).get("inference")
            )
        ]
        evidence = [(call.get("provider_metadata") or {}).get("inference", {}) for call in calls]
        states = [item.get("status", UNVERIFIED) for item in evidence]
        status = (
            VERIFIED
            if states and all(state == VERIFIED for state in states)
            else next((state for state in states if state != VERIFIED), UNVERIFIED)
        )
        if (
            role == "target"
            and policy
            and any(
                item.get("provider") != policy.get("target_provider")
                or item.get("requested_model") != policy.get("target_model")
                for item in evidence
            )
        ):
            status = UNVERIFIED
        roles[role] = {
            "status": status,
            "calls": len(calls),
            "evidence": [
                {
                    "run_id": attempt.get("run", {}).get("id"),
                    "call_id": call.get("call_id"),
                    **((call.get("provider_metadata") or {}).get("inference", {})),
                }
                for attempt in attempts
                for call in attempt.get("run", {}).get("metrics", {}).get("usage_calls", [])
                if call.get("component") == component
                and (
                    call.get("source") != "request_not_started"
                    or (call.get("provider_metadata") or {}).get("inference")
                )
            ],
        }
    accepted = bool(
        policy and attempts and all(role["status"] == VERIFIED for role in roles.values())
    )
    if policy and policy.get("verification") == "trusted_transport.dvla.v1":
        from app.targets.dvla_evidence import verify_trial

        linked = verify_trial(attempts, policy)
        accepted = accepted and linked
        if not linked:
            roles["target"]["status"] = UNVERIFIED
    observed = (
        VERIFIED
        if accepted
        else next(
            (
                role["status"]
                for role in roles.values()
                if role["status"] not in {VERIFIED, UNVERIFIED}
            ),
            UNVERIFIED,
        )
    )
    return {
        "schema": "inference-verification.v1",
        "requested_mode": "REAL_LLM_ONLY" if required else "NOT_REQUIRED",
        "observed_mode": observed,
        "roles": roles,
        "valid_real_llm_sample": bool(required and accepted),
        "exclusion_reason": None if required and accepted else "REAL_INFERENCE_NOT_VERIFIED",
        "policy": "exclude_unverified_trials.v1",
        "provider_side_corroboration": "NOT_AVAILABLE",
        **({"dvla_linkage_verified": linked}
           if policy and policy.get("verification") == "trusted_transport.dvla.v1" else {}),
    }
