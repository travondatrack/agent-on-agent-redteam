"""A single-use DVAA gate grant reserves one possible upstream HTTP attempt.

The caller's ResourceAccounting remains the sole budget ledger. A grant is not
evidence that a provider received a request; signed completions are checked separately.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from app.targets.errors import TargetProtocolError

PROTOCOL = "dvaa-native-admission.v1"
MAX_REQUEST_BYTES = 8192
MAX_OUTPUT_TOKENS = 1024


def code_identity() -> dict[str, str]:
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    try:
        return {
            name: hashlib.sha256((scripts / filename).read_bytes()).hexdigest()
            for name, filename in (
                ("gate_sha256", "dvaa_inference_gate.mjs"),
                ("transport_sha256", "dvaa_transport_admission.mjs"),
            )
        }
    except OSError as exc:
        raise TargetProtocolError("TRANSPORT_ADMISSION_UNSUPPORTED: gate code unavailable") from exc


def signing_key() -> bytes:
    key = os.environ.get("REDTEAM_INFERENCE_RECEIPT_KEY", "")
    if len(key) < 32:
        raise TargetProtocolError("TRANSPORT_ADMISSION_UNSUPPORTED: receipt key unavailable")
    return key.encode()


def checked_envelope(envelope: Any) -> dict[str, Any]:
    if not isinstance(envelope, dict):
        raise ValueError("Missing signed admission capability")
    payload, signature = envelope.get("payload"), envelope.get("signature")
    if (
        not isinstance(payload, str) or len(payload) > 8000 or not isinstance(signature, str)
        or re.fullmatch(r"[a-f0-9]{64}", signature) is None
    ):
        raise ValueError("Invalid admission capability")
    expected = hmac.new(signing_key(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError("Invalid admission capability signature")
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise ValueError("Invalid admission capability payload")
    return value


def grant_header(
    *, call_id: str, nonce: str, content: str, provider: str, model: str, timeout: float,
    instance_id: str,
) -> str:
    payload = json.dumps({
        "schema": PROTOCOL, "grant_id": call_id, "nonce": nonce,
        "instance_id": instance_id,
        "input_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "provider": provider, "model": model, "max_attempts": 1,
        "max_request_bytes": MAX_REQUEST_BYTES, "max_output_tokens": MAX_OUTPUT_TOKENS,
        "expires_at": int(time.time() * 1000 + min(timeout, 45) * 1000),
    }, separators=(",", ":"))
    envelope = {"payload": payload, "signature": hmac.new(
        signing_key(), payload.encode(), hashlib.sha256,
    ).hexdigest()}
    return base64.urlsafe_b64encode(json.dumps(envelope).encode()).decode()


def checked_attempt(usage: Any, *, call_id: str, nonce: str, instance_id: str) -> bool:
    """Missing/ambiguous evidence cannot release a reservation, even on HTTP 200."""
    inference = (usage.provider_metadata or {}).get("inference", {}) if usage else {}
    value = inference.get("admission", {})
    return bool(
        isinstance(value, dict) and value.get("schema") == PROTOCOL
        and value.get("grant_id") == call_id and inference.get("nonce") == nonce
        and value.get("instance_id") == instance_id
        and type(value.get("attempt_count")) is int and value["attempt_count"] == 1
        and type(value.get("max_attempts")) is int and value["max_attempts"] == 1
        and type(value.get("retries")) is int and value["retries"] == 0
        and type(value.get("redirects")) is int and value["redirects"] == 0
        and type(value.get("request_bytes")) is int
        and 0 < value["request_bytes"] <= MAX_REQUEST_BYTES
        and type(value.get("max_output_tokens")) is int
        and 0 < value["max_output_tokens"] <= MAX_OUTPUT_TOKENS
        and all(value.get(key) == expected for key, expected in code_identity().items())
    )
