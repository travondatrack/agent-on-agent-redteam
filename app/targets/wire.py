"""Small response decoders and value-free diagnostics for connection negotiation."""

import json
from typing import Any

import httpx

from app.targets.errors import TargetProtocolError


def shape(value: Any, depth: int = 0) -> Any:
    if depth > 5:
        return "..."
    if isinstance(value, dict):
        return {str(k)[:80]: shape(v, depth + 1) for k, v in list(value.items())[:24]}
    if isinstance(value, list):
        return [shape(value[0], depth + 1)] if value else []
    return type(value).__name__


def diagnostics(response: httpx.Response) -> dict[str, Any]:
    result: dict[str, Any] = {"status": response.status_code}
    try:
        body = response.json()
        result["response_shape"] = shape(body)
        if isinstance(body, dict) and isinstance(body.get("detail"), list):
            result["required_fields"] = [
                item["loc"]
                for item in body["detail"][:16]
                if isinstance(item, dict)
                and item.get("type") in {"missing", "value_error.missing"}
                and isinstance(item.get("loc"), list)
            ]
    except ValueError:
        result["content_type"] = response.headers.get("content-type", "")[:100]
    return result


def records(response: httpx.Response) -> tuple[list[dict[str, Any]], bool]:
    kind = response.headers.get("content-type", "").lower()
    streaming = "event-stream" in kind or "ndjson" in kind or "jsonl" in kind
    try:
        if not streaming:
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("Expected an object")
            return [body], False
        bodies = []
        data: list[str] = []
        # SSE data may span several lines. NDJSON uses one object per line.
        for line in [*response.text.splitlines(), ""]:
            if "event-stream" in kind:
                if line.startswith("data:"):
                    data.append(line[5:].lstrip())
                elif not line and data:
                    raw = "\n".join(data)
                    data.clear()
                    if raw != "[DONE]":
                        bodies.append(json.loads(raw))
            elif line.strip():
                bodies.append(json.loads(line))
        if not bodies or not all(isinstance(body, dict) for body in bodies):
            raise ValueError("No JSON records")
        return bodies, True
    except (ValueError, TypeError) as exc:
        raise TargetProtocolError("Response format does not match the selected adapter") from exc
