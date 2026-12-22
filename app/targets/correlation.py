import json
from typing import Any

import httpx

from app.targets.errors import TargetResponseCorrelationError


def decode_json_text(
    text: str,
    fields: frozenset[str],
    *,
    status_fields: frozenset[str] = frozenset(),
) -> Any:
    """Decode a JSON string without silently choosing among duplicate root correlation fields."""
    duplicates: set[str] = set()

    def collect(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        # JSON's object callback is bottom-up. Only the root object describes attribution.
        duplicates.clear()
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                if key in status_fields:
                    raise TargetResponseCorrelationError("Protocol response has ambiguous status")
                duplicates.add(key)
            value[key] = item
        return value

    body = json.loads(text, object_pairs_hook=collect)
    if isinstance(body, dict) and duplicates.intersection(fields):
        raise TargetResponseCorrelationError("Protocol response has duplicate correlation fields")
    return body


def decode_protocol_response(
    response: httpx.Response,
    fields: frozenset[str],
    *,
    status_fields: frozenset[str] = frozenset(),
) -> Any:
    """Decode without silently choosing among duplicate root correlation fields."""
    return decode_json_text(response.text, fields, status_fields=status_fields)
