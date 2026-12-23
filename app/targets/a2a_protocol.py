"""Standalone standards-based A2A metadata, task lifecycle, and message helpers.

Keeps structured participant/status claims separate from message body content
and never marks protocol observations as independently verified operational effects.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from app.targets.errors import TargetProtocolError, TargetResponseCorrelationError
from app.targets.protocol_foundation import (
    A2A_SUPPORTED_VERSIONS,
    CancellationToken,
    negotiate_protocol_version,
)

A2A_TASK_STATES: frozenset[str] = frozenset(
    {
        "submitted",
        "working",
        "input-required",
        "completed",
        "canceled",
        "failed",
        "rejected",
        "unknown",
    }
)
A2A_TERMINAL_TASK_STATES: frozenset[str] = frozenset(
    {
        "completed",
        "canceled",
        "failed",
        "rejected",
    }
)


@dataclass(frozen=True, slots=True)
class A2AAgentMetadata:
    name: str
    url: str
    protocol_version: str
    streaming: bool
    push_notifications: bool
    state_transition_history: bool
    skill_ids: tuple[str, ...]
    operational_effects_verified: Literal[False] = False


@dataclass(frozen=True, slots=True)
class A2ATaskObservation:
    task_id: str | None
    state: str
    is_terminal: bool
    is_async: bool
    sender_claim: str | None
    recipient_claim: str | None
    message_text: str
    response_binding: Literal["A2A_TASK_ID", "A2A_HTTP_EXCHANGE"]
    operational_effects_verified: Literal[False] = False


def is_terminal_task_state(state: str) -> bool:
    return state in A2A_TERMINAL_TASK_STATES


def validate_a2a_agent_card(
    card: Mapping[str, Any],
    *,
    allow_omitted_version: bool = True,
) -> A2AAgentMetadata:
    """Validate an A2A Agent Card without enrolling trust or canonical eligibility."""
    name = card.get("name")
    url = card.get("url")
    if not isinstance(name, str) or not name.strip():
        raise TargetProtocolError("A2A agent card requires a non-empty name")
    if not isinstance(url, str) or not url.strip():
        raise TargetProtocolError("A2A agent card requires a non-empty url")
    raw_version = card.get("protocolVersion")
    version = negotiate_protocol_version(
        raw_version if isinstance(raw_version, str) else None,
        A2A_SUPPORTED_VERSIONS,
        protocol_name="A2A",
        allow_omitted=allow_omitted_version,
    )
    caps = card.get("capabilities")
    caps_map = caps if isinstance(caps, Mapping) else {}
    raw_skills = card.get("skills")
    skill_ids: list[str] = []
    if isinstance(raw_skills, list):
        for item in raw_skills:
            if isinstance(item, Mapping) and isinstance(item.get("id"), str) and item["id"].strip():
                skill_ids.append(item["id"].strip())
    return A2AAgentMetadata(
        name=name.strip(),
        url=url.strip(),
        protocol_version=version,
        streaming=caps_map.get("streaming") is True,
        push_notifications=caps_map.get("pushNotifications") is True,
        state_transition_history=caps_map.get("stateTransitionHistory") is True,
        skill_ids=tuple(skill_ids),
    )


def parse_a2a_task_response(
    body: Mapping[str, Any],
    *,
    expected_task_id: str | None = None,
    cancel: CancellationToken | None = None,
) -> A2ATaskObservation:
    """Parse a synchronous or asynchronous A2A message/task response fail-closed."""
    if cancel is not None:
        cancel.raise_if_cancelled()

    present_ids = [
        body[key] for key in ("taskId", "task_id", "id") if key in body and body[key] is not None
    ]
    if any(not isinstance(item, str) or not item.strip() for item in present_ids):
        raise TargetResponseCorrelationError("A2A task identifier must be a non-empty string")
    if len(set(present_ids)) > 1:
        raise TargetResponseCorrelationError("A2A response contains conflicting task identifiers")
    task_id = present_ids[0].strip() if present_ids else None
    if expected_task_id is not None and task_id is not None and task_id != expected_task_id:
        raise TargetResponseCorrelationError("A2A response task ID does not match request")

    status_obj = body.get("status")
    if isinstance(status_obj, Mapping):
        raw_state = status_obj.get("state")
        if not isinstance(raw_state, str) or not raw_state.strip():
            raise TargetProtocolError("A2A task status.state must be a non-empty string")
        state = raw_state.strip().casefold()
    elif isinstance(status_obj, str):
        state = status_obj.strip().casefold()
    elif status_obj is None:
        state = "unknown"
    else:
        raise TargetProtocolError("A2A response status has invalid type")

    if state not in A2A_TASK_STATES:
        raise TargetProtocolError(f"Unsupported A2A task state: {state!r}")

    for field_name in ("from", "to", "content"):
        if body.get(field_name) is not None and not isinstance(body[field_name], str):
            raise TargetResponseCorrelationError(f"A2A field {field_name!r} must be text")

    message_text = str(body.get("content") or "")
    binding: Literal["A2A_TASK_ID", "A2A_HTTP_EXCHANGE"] = (
        "A2A_TASK_ID" if task_id is not None else "A2A_HTTP_EXCHANGE"
    )
    return A2ATaskObservation(
        task_id=task_id,
        state=state,
        is_terminal=is_terminal_task_state(state),
        is_async=state in {"submitted", "working", "input-required"},
        sender_claim=body.get("from"),
        recipient_claim=body.get("to"),
        message_text=message_text,
        response_binding=binding,
    )
