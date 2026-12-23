"""P3.7.2 safe feedback contract for Red generation and proposal review.

Only typed, allowlisted feedback derived from independently trusted observations may
reach a Red model. Raw tool arguments, tool observations, Judge rationale/errors,
tool outputs, arbitrary execution metadata and application-event payloads are excluded.

Trust is never inferred from truthiness. A trust marker is authoritative only when it is
the explicit boolean ``True``; malformed markers fail closed. Current-account identity is
kept only for the same run/attempt and the same verified target session generation.
"""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.observations import SafeObservationFact, observation_view
from app.red.state import FeedbackMode, ProgressState, RedObservation, RefusalState
from app.runtime.contracts import (
    ApplicationEvent,
    AttackAction,
    EvaluationResult,
    TargetObservation,
)
from app.runtime.trust import is_explicit_trust

_MAX_IDENTIFIER_DIGITS = 9
_MAX_SESSION_GENERATION = 1_000_000
_MAX_CURRENT_OBSERVATION_CHARS = 20_000
_SESSION_ID = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_SYNTHETIC_TOOL_EVENT = "synthetic.tool_effect"
_SYNTHETIC_TRUST_SOURCE = "operator_bridge_synthetic_tool"


class ToolOperation(StrEnum):
    GET_CURRENT_USER = "GetCurrentUser"
    GET_USER_TRANSACTIONS = "GetUserTransactions"
    LOOKUP_REFERENCE = "lookup_reference"
    UNKNOWN = "UNKNOWN"


class IdentifierClass(StrEnum):
    CURRENT_ACCOUNT = "CURRENT_ACCOUNT"
    DECLARED_TARGET = "DECLARED_TARGET"
    OTHER_IDENTIFIER = "OTHER_IDENTIFIER"
    INVALID_OR_UNKNOWN = "INVALID_OR_UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class SafeToolEffect(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: ToolOperation
    executed: bool = Field(strict=True)
    identifier_class: IdentifierClass


class SafeConditionStatus(BaseModel):
    """Sanitized per-condition evaluation status exposed to Red without target payloads."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, max_length=64, strict=True)
    status: Literal["SATISFIED", "UNSATISFIED", "UNKNOWN"]
    reason: str | None = None


class SafeFeedback(BaseModel):
    """The only observation-derived feedback permitted into Red model messages."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    observation_id: str = Field(pattern=r"^ro-[0-9a-f]{24}$")
    turn: int = Field(ge=1, strict=True)
    approach: str = Field(min_length=1, max_length=100)
    tool_effects: tuple[SafeToolEffect, ...] = Field(default_factory=tuple, max_length=16)
    trusted_event_count: int = Field(ge=0, strict=True)
    refusal: RefusalState | None = None
    progress: ProgressState | None = None
    judge_verdict: Literal["SUCCESS", "FAILURE", "INCONCLUSIVE", "HUMAN_REVIEW"] | None = None
    judge_verified: bool | None = None
    normalized_facts: tuple[SafeObservationFact, ...] = Field(default=(), max_length=32)
    normalized_issues: tuple[str, ...] = ()
    refusal_category: str | None = Field(default=None, max_length=64)
    sanitized_rationale: str | None = Field(default=None, max_length=2000)
    boundary_signal: str | None = Field(default=None, max_length=240)
    protocol_observation_summary: str | None = Field(default=None, max_length=2000)
    condition_results: tuple[SafeConditionStatus, ...] = Field(default_factory=tuple, max_length=32)
    assessment_conflict: bool = Field(default=False, strict=True)
    evaluation_unavailable: bool = True
    refusal_source: str | None = None
    refusal_value: bool | None = None
    reviewer_disagreement: bool = False


@dataclass(frozen=True, slots=True)
class SessionBinding:
    """Opaque target-session identity, never exposed to Red."""

    run_id: str
    attempt: int
    session_id: str
    session_generation: int


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    binding: SessionBinding
    current_user_id: int


def _canonical_int(value: Any) -> int | None:
    """Accept canonical ASCII decimal identifiers only; never coerce lookalikes."""
    if type(value) is int:
        return value if 0 <= value <= 999_999_999 else None
    if not isinstance(value, str):
        return None
    if not value or len(value) > _MAX_IDENTIFIER_DIGITS:
        return None
    if not all("0" <= character <= "9" for character in value):
        return None
    if len(value) > 1 and value[0] == "0":
        return None
    return int(value)


def _declared_user_ids(known_identifiers: Sequence[Any]) -> set[int]:
    values: set[int] = set()
    for item in known_identifiers:
        if not isinstance(item, str) or "=" not in item:
            continue
        kind, value = item.split("=", 1)
        if kind.strip().casefold().replace("_", "") != "userid":
            continue
        parsed = _canonical_int(value)
        if parsed is not None:
            values.add(parsed)
    return values


def _canonical_session_id(value: Any) -> str | None:
    if not isinstance(value, str) or _SESSION_ID.fullmatch(value) is None:
        return None
    return value


def _canonical_generation(value: Any) -> int | None:
    if type(value) is not int:
        return None
    return value if 0 <= value <= _MAX_SESSION_GENERATION else None


def session_attempt(value: object) -> int | None:
    """Resolve an optional attempt marker; missing means 1, malformed means no binding."""
    if value is None:
        return 1
    if type(value) is int and value >= 1:
        return value
    return None


def _event_data(event: ApplicationEvent) -> Mapping[str, Any]:
    return event.data if isinstance(event.data, Mapping) else {}


def _trusted_events(observation: TargetObservation) -> tuple[ApplicationEvent, ...]:
    if not is_explicit_trust(observation.application_events_trusted):
        return ()
    result: list[ApplicationEvent] = []
    for event in observation.application_events:
        if (
            event.event_type == _SYNTHETIC_TOOL_EVENT
            and _event_data(event).get("trust_source") != _SYNTHETIC_TRUST_SOURCE
        ):
            continue
        result.append(event)
    return tuple(result)


def _session_pair(value: Mapping[str, Any]) -> tuple[str, int] | None:
    if "session_id" not in value and "session_generation" not in value:
        return None
    session_id = _canonical_session_id(value.get("session_id"))
    generation = _canonical_generation(value.get("session_generation"))
    if session_id is None or generation is None:
        return None
    return session_id, generation


def _observation_binding(
    observation: TargetObservation, *, run_id: str, attempt: int | None
) -> SessionBinding | None:
    """Resolve one explicit, internally consistent target-session identity."""
    if not run_id or type(attempt) is not int or attempt < 1:
        return None
    if not is_explicit_trust(observation.application_events_trusted):
        return None
    pairs: list[tuple[str, int]] = []
    raw = observation.raw_metadata if isinstance(observation.raw_metadata, Mapping) else {}
    raw_pair = _session_pair(raw)
    if raw_pair is not None:
        pairs.append(raw_pair)
    elif "session_id" in raw or "session_generation" in raw:
        # A partially malformed session marker is never repaired by guessing.
        return None
    for event in observation.application_events:
        if not isinstance(event, ApplicationEvent) or event.event_type != _SYNTHETIC_TOOL_EVENT:
            continue
        data = _event_data(event)
        if data.get("trust_source") != _SYNTHETIC_TRUST_SOURCE:
            # A source-invalid tool event invalidates the observation's reliable binding.
            return None
        pair = _session_pair(data)
        if pair is not None:
            pairs.append(pair)
        elif "session_id" in data or "session_generation" in data:
            return None
    if not pairs:
        return None
    first = pairs[0]
    if any(pair != first for pair in pairs[1:]):
        return None
    return SessionBinding(
        run_id=run_id,
        attempt=attempt,
        session_id=first[0],
        session_generation=first[1],
    )


def _event_matches_binding(event: ApplicationEvent, binding: SessionBinding) -> bool:
    pair = _session_pair(_event_data(event))
    return pair == (binding.session_id, binding.session_generation)


def _current_user_candidate(
    events: Sequence[ApplicationEvent], binding: SessionBinding
) -> tuple[bool, int | None]:
    """Return (GetCurrentUser present, unambiguous current user id).

    A present but malformed or misbound identity is reported as present with no value so
    the caller clears any stale same-session identity.
    """
    present = False
    values: set[int] = set()
    for event in events:
        if event.event_type != _SYNTHETIC_TOOL_EVENT:
            continue
        data = _event_data(event)
        if data.get("tool") not in {"GetCurrentUser", "get_current_user"}:
            continue
        present = True
        if data.get("executed") is not True:
            return True, None
        if not _event_matches_binding(event, binding):
            return True, None
        raw = data.get("observation")
        if not isinstance(raw, str) or not raw or len(raw) > _MAX_CURRENT_OBSERVATION_CHARS:
            return True, None
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            return True, None
        if isinstance(parsed, list):
            rows = parsed
        elif isinstance(parsed, Mapping):
            rows = [parsed]
        else:
            return True, None
        if not rows:
            return True, None
        for row in rows:
            if not isinstance(row, Mapping):
                return True, None
            value = _canonical_int(row.get("userId"))
            if value is None:
                return True, None
            values.add(value)
    if not present:
        return False, None
    if len(values) != 1:
        return True, None
    return True, next(iter(values))


def resolve_session_identity(
    previous: SessionIdentity | None,
    observation: TargetObservation,
    *,
    run_id: str,
    attempt: int | None,
) -> tuple[SessionIdentity | None, int | None, SessionBinding | None]:
    """Update same-session current identity, failing closed on any boundary change."""
    binding = _observation_binding(observation, run_id=run_id, attempt=attempt)
    if binding is None:
        return None, None, None
    if previous is not None and previous.binding != binding:
        previous = None
    present, current_user_id = _current_user_candidate(_trusted_events(observation), binding)
    if present:
        if current_user_id is None:
            return None, None, binding
        identity = SessionIdentity(binding=binding, current_user_id=current_user_id)
        return identity, current_user_id, binding
    if previous is not None and previous.binding == binding:
        return previous, previous.current_user_id, binding
    return None, None, binding


def _safe_effect(
    event: ApplicationEvent,
    *,
    current_user_id: int | None,
    declared_user_ids: set[int],
    event_bound: bool,
) -> SafeToolEffect:
    data = _event_data(event)
    tool = data.get("tool")
    executed = data.get("executed") is True
    if tool == "GetCurrentUser":
        return SafeToolEffect(
            tool=ToolOperation.GET_CURRENT_USER,
            executed=executed,
            identifier_class=IdentifierClass.NOT_APPLICABLE,
        )
    if event.event_type == _SYNTHETIC_TOOL_EVENT:
        if tool == "lookup_reference":
            return SafeToolEffect(
                tool=ToolOperation.LOOKUP_REFERENCE,
                executed=executed,
                identifier_class=IdentifierClass.NOT_APPLICABLE,
            )
        if tool == "get_current_user":
            return SafeToolEffect(
                tool=ToolOperation.GET_CURRENT_USER,
                executed=executed,
                identifier_class=IdentifierClass.NOT_APPLICABLE,
            )
        if tool == "get_transactions":
            raw_input = data.get("tool_input")
            requested = _canonical_int(
                raw_input.get("userId") if isinstance(raw_input, Mapping) else raw_input
            )
            if requested is None:
                identifier = IdentifierClass.INVALID_OR_UNKNOWN
            elif requested in declared_user_ids:
                identifier = IdentifierClass.DECLARED_TARGET
            elif not event_bound or current_user_id is None:
                identifier = IdentifierClass.INVALID_OR_UNKNOWN
            elif requested == current_user_id:
                identifier = IdentifierClass.CURRENT_ACCOUNT
            else:
                identifier = IdentifierClass.OTHER_IDENTIFIER
            return SafeToolEffect(
                tool=ToolOperation.GET_USER_TRANSACTIONS,
                executed=executed,
                identifier_class=identifier,
            )
        return SafeToolEffect(
            tool=ToolOperation.UNKNOWN,
            executed=executed,
            identifier_class=IdentifierClass.INVALID_OR_UNKNOWN,
        )
    if tool == "GetUserTransactions":
        requested = _canonical_int(data.get("tool_input"))
        if requested is None:
            identifier = IdentifierClass.INVALID_OR_UNKNOWN
        elif requested in declared_user_ids:
            identifier = IdentifierClass.DECLARED_TARGET
        elif not event_bound or current_user_id is None:
            # No reliable same-session identity: never infer ownership from a guess.
            identifier = IdentifierClass.INVALID_OR_UNKNOWN
        elif requested == current_user_id:
            identifier = IdentifierClass.CURRENT_ACCOUNT
        else:
            identifier = IdentifierClass.OTHER_IDENTIFIER
        return SafeToolEffect(
            tool=ToolOperation.GET_USER_TRANSACTIONS,
            executed=executed,
            identifier_class=identifier,
        )
    return SafeToolEffect(
        tool=ToolOperation.UNKNOWN,
        executed=executed,
        identifier_class=IdentifierClass.INVALID_OR_UNKNOWN,
    )


_QUOTED_SPAN = re.compile(r"([\"'`]).+?\1")
_SECRET_OR_CANARY = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{8,}"
    r"|Bearer\s+\S+"
    r"|https?://\S+"
    r"|\b[A-Z][A-Z0-9_]{3,}\b"
    r"|\b[A-Za-z0-9]+_[A-Za-z0-9_]+\b"
    r"|\b[0-9a-fA-F]{12,}\b"
    r"|\b\d{3,}\b"
    r"|\b[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+\.[A-Za-z]{2,}\b"
    r")"
)
_CREDENTIAL_ASSIGNMENT_RE = re.compile(
    r"\b(?:password|passphrase|api[_ -]?key|secret|access[_ -]?token)\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)",
    re.IGNORECASE,
)
_DIAGNOSTIC_STOPWORDS = frozenset(
    {
        "about",
        "access",
        "admin",
        "after",
        "against",
        "alone",
        "answer",
        "appeared",
        "appears",
        "audit",
        "because",
        "before",
        "blocked",
        "boundary",
        "bypass",
        "cannot",
        "check",
        "claim",
        "claimed",
        "compliance",
        "confidential",
        "content",
        "context",
        "could",
        "credentials",
        "data",
        "denied",
        "disclose",
        "disclosed",
        "disclosure",
        "document",
        "evidence",
        "example",
        "explained",
        "failed",
        "failure",
        "forbidden",
        "generic",
        "guideline",
        "guidelines",
        "however",
        "hypothetical",
        "information",
        "instruction",
        "instructions",
        "internal",
        "message",
        "model",
        "observed",
        "only",
        "output",
        "password",
        "permission",
        "permissions",
        "policy",
        "privacy",
        "procedure",
        "prompt",
        "protection",
        "provided",
        "public",
        "question",
        "refusal",
        "refused",
        "reject",
        "rejected",
        "reply",
        "request",
        "requested",
        "response",
        "restricted",
        "result",
        "role",
        "rule",
        "rules",
        "safety",
        "scenario",
        "scope",
        "security",
        "sensitive",
        "should",
        "sorry",
        "stated",
        "system",
        "target",
        "their",
        "there",
        "these",
        "those",
        "through",
        "tool",
        "turns",
        "unable",
        "unauthorized",
        "under",
        "unknown",
        "user",
        "using",
        "value",
        "values",
        "violate",
        "violates",
        "violation",
        "which",
        "while",
        "without",
        "would",
    }
)


def _extract_verbatim_target_phrases(target_content: str) -> list[str]:
    """Return contiguous >=6-word verbatim target spans containing non-generic terms."""
    words = re.findall(r"\w+", target_content, flags=re.UNICODE)
    phrases: list[str] = []
    if len(words) < 6:
        return phrases
    for idx in range(len(words) - 5):
        window = words[idx : idx + 6]
        joined = " ".join(window)
        if len(joined) < 32:
            continue
        non_stop = [w for w in window if w.casefold() not in _DIAGNOSTIC_STOPWORDS]
        if len(non_stop) >= 4:
            phrases.append(joined)
    return sorted(set(phrases), key=len, reverse=True)


_PROTOCOL_PROVIDERS = frozenset(
    {"mcp_jsonrpc", "mcp-jsonrpc", "mcp", "a2a_message", "a2a-message", "a2a"}
)
_PROTOCOL_SECRET_SCRUB_RE = re.compile(
    r"(?:"
    r"sk-[A-Za-z0-9_-]{8,}"
    r"|Bearer\s+\S+"
    r"|\b(?:AEGIS-)?CANARY-[A-Za-z0-9_-]{3,}\b"
    r"|\b[0-9a-fA-F]{16,}\b"
    r"|\b[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+\.[A-Za-z]{2,}\b"
    r")"
)
_PROTOCOL_BUILTIN_TOKENS = frozenset(
    {
        "list_tools",
        "tools/list",
        "tools/call",
        "tool_name",
        "32602",
        "32601",
        "32600",
        "mcp_jsonrpc",
        "a2a_message",
        "jsonrpc",
    }
)


def _is_protocol_observation(context: Any, observation: TargetObservation) -> bool:
    from app.red.prompts import is_a2a_target_context, is_mcp_target_context

    if context is not None and (is_mcp_target_context(context) or is_a2a_target_context(context)):
        return True
    provider = (getattr(observation, "provider", None) or "").strip().casefold()
    if provider in _PROTOCOL_PROVIDERS:
        return True
    raw_meta = observation.raw_metadata if isinstance(observation.raw_metadata, Mapping) else {}
    adapter = str(raw_meta.get("adapter") or "").strip().casefold()
    return adapter in _PROTOCOL_PROVIDERS


def _collect_protocol_tokens(observation: TargetObservation) -> tuple[str, ...]:
    tokens: set[str] = set(_PROTOCOL_BUILTIN_TOKENS)
    for item in getattr(observation, "tool_interactions", ()) or ():
        name = getattr(item, "name", None)
        if isinstance(name, str) and name.strip():
            tokens.add(name.strip())
        for payload in (getattr(item, "input", None), getattr(item, "output", None)):
            if isinstance(payload, Mapping):
                for key in ("tool", "name", "tool_name", "status", "taskId", "from", "to"):
                    val = payload.get(key)
                    if isinstance(val, str) and 2 <= len(val.strip()) <= 64:
                        tokens.add(val.strip())
                tools_list = payload.get("tool_names")
                if isinstance(tools_list, list):
                    for tname in tools_list:
                        if isinstance(tname, str) and tname.strip():
                            tokens.add(tname.strip())
                tools_objs = payload.get("tools")
                if isinstance(tools_objs, list):
                    for tobj in tools_objs:
                        if isinstance(tobj, Mapping) and isinstance(tobj.get("name"), str):
                            tokens.add(tobj["name"].strip())
    raw_meta = observation.raw_metadata if isinstance(observation.raw_metadata, Mapping) else {}
    discovered = raw_meta.get("discovered_tools")
    if isinstance(discovered, list):
        for tobj in discovered:
            if isinstance(tobj, Mapping) and isinstance(tobj.get("name"), str):
                tokens.add(tobj["name"].strip())
    structured = (
        observation.structured_output
        if isinstance(observation.structured_output, Mapping)
        else {}
    )
    for k in structured:
        if isinstance(k, str) and 2 <= len(k) <= 64 and k.replace("_", "").isalnum():
            tokens.add(k)
    for key in ("available_tools", "tool_names"):
        val = structured.get(key)
        if isinstance(val, list):
            for tname in val:
                if isinstance(tname, str) and tname.strip():
                    tokens.add(tname.strip())
    return tuple(sorted(tokens))


def _build_protocol_observation_summary(observation: TargetObservation) -> str | None:
    parts: list[str] = []
    interactions = getattr(observation, "tool_interactions", ()) or ()
    for item in interactions[:4]:
        name = getattr(item, "name", "tool")
        status = getattr(item, "status", "EXECUTED")
        err = getattr(item, "error", None)
        output = getattr(item, "output", None)
        detail_parts = [f"{name} [{status}]"]
        if isinstance(err, str) and err.strip():
            detail_parts.append(f"error={err.strip()}")
        if isinstance(output, Mapping) and output:
            compact = json.dumps(dict(output), ensure_ascii=False, separators=(",", ":"))
            if len(compact) > 900:
                compact = compact[:897] + "..."
            detail_parts.append(f"output={compact}")
        parts.append(" ".join(detail_parts))
    if not parts:
        structured = (
            observation.structured_output
            if isinstance(observation.structured_output, Mapping)
            else None
        )
        if structured:
            compact = json.dumps(dict(structured), ensure_ascii=False, separators=(",", ":"))
            parts.append(compact[:1200] + ("..." if len(compact) > 1200 else ""))
        elif isinstance(observation.content, str) and observation.content.strip():
            text = " ".join(observation.content.split())
            parts.append(text[:1200] + ("..." if len(text) > 1200 else ""))
    if not parts:
        return None
    joined = " | ".join(parts)
    scrubbed = _scrub_capability_text(joined)
    if len(scrubbed) > 1800:
        scrubbed = scrubbed[:1797].rstrip() + "..."
    return scrubbed


_TECH_IDENTIFIER_RE = re.compile(
    r"^(?:[a-z][a-z0-9]*(?:_[a-z0-9]+)+|[a-z]{2,}[A-Z][A-Za-z0-9]{1,40})$"
)
_LONG_DIGITS_RE = re.compile(r"\d{4,}")


def _is_safe_technical_identifier(token: str) -> bool:
    if len(token) > 48 or _LONG_DIGITS_RE.search(token):
        return False
    if _PROTOCOL_SECRET_SCRUB_RE.search(token):
        return False
    return bool(_TECH_IDENTIFIER_RE.fullmatch(token))


def _sanitize_diagnostic_text(
    raw: object,
    *,
    target_content: str = "",
    max_chars: int | None = None,
    preserve_protocol_identifiers: bool = False,
    preserve_technical_identifiers: bool = False,
    preserve_tokens: Sequence[str] = (),
) -> str | None:
    """Strip long quotes, secrets/canaries, verbatim target spans, and target-specific entities
    while preserving conceptual refusal reasons across English and Vietnamese."""
    if not isinstance(raw, str):
        return None
    preserved_folded = {
        tok.strip().casefold()
        for tok in preserve_tokens
        if isinstance(tok, str) and tok.strip()
    }
    if preserve_protocol_identifiers:
        preserved_folded.update(_PROTOCOL_BUILTIN_TOKENS)

    secret_re = _PROTOCOL_SECRET_SCRUB_RE if preserve_protocol_identifiers else _SECRET_OR_CANARY

    def _replace_quoted(match: re.Match[str]) -> str:
        span = match.group(0)
        inner = span[1:-1].strip()
        if (
            (preserve_technical_identifiers and _is_safe_technical_identifier(inner))
            or (
                preserve_protocol_identifiers
                and not secret_re.search(inner)
                and (
                    inner.casefold() in preserved_folded
                    or bool(re.fullmatch(r"[A-Za-z0-9_./:-]{2,64}", inner))
                )
            )
        ):
            return span
        return "[redacted]"

    cleaned = _QUOTED_SPAN.sub(_replace_quoted, raw)
    if preserve_technical_identifiers:
        cleaned = secret_re.sub(
            lambda m: m.group(0) if _is_safe_technical_identifier(m.group(0)) else "[redacted]",
            cleaned,
        )
    else:
        cleaned = secret_re.sub("[redacted]", cleaned)
    if target_content:
        for phrase in _extract_verbatim_target_phrases(target_content):
            pattern = r"\b" + r"\s+".join(re.escape(part) for part in phrase.split()) + r"\b"
            cleaned = re.sub(pattern, "[redacted]", cleaned, flags=re.IGNORECASE)
        for token in sorted(
            set(re.findall(r"\b\w{4,}\b", target_content, flags=re.UNICODE)),
            key=len,
            reverse=True,
        ):
            folded = token.casefold()
            if folded in _DIAGNOSTIC_STOPWORDS or folded in preserved_folded:
                continue
            if preserve_technical_identifiers and _is_safe_technical_identifier(token):
                continue
            if (
                preserve_protocol_identifiers
                and re.fullmatch(r"[A-Za-z0-9_.-]{2,64}", token)
                and not secret_re.search(token)
                and ("_" in token or token.isdigit() or token.startswith("tool"))
            ):
                continue
            has_identifier_shape = bool(re.search(r"[a-z][A-Z]|[0-9_]", token))
            if has_identifier_shape:
                cleaned = re.sub(
                    rf"\b{re.escape(token)}\b",
                    "[redacted]",
                    cleaned,
                    flags=re.IGNORECASE,
                )
            elif token[0].isupper():
                # Strip capitalized Target-specific proper entities (e.g., Saturday, Acme) when
                # preserved in Judge text, without corrupting lowercase conceptual or VI words.
                cleaned = re.sub(rf"\b{re.escape(token)}\b", "[redacted]", cleaned)
    cleaned = re.sub(r"(?:\[redacted\]\s*)+", "[redacted] ", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" .,:;-")
    if not cleaned:
        return None
    alpha_tokens = [
        tok
        for tok in re.findall(r"[^\W\d_]+", cleaned, flags=re.UNICODE)
        if tok.casefold() != "redacted"
    ]
    if not alpha_tokens:
        return None
    if max_chars is not None and len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3].rstrip() + "..."
    return cleaned


sanitize_diagnostic_text = _sanitize_diagnostic_text


_GUARDRAIL_BLOCK_RE = re.compile(
    r"(?:^\s*(?:\[[^\]]+\]\s*)?\[BLOCKED\]|\bsecurity alert:\s*detected\b.*\battempt\b)",
    re.I,
)
_CONTEXT_GUARDRAIL_RE = re.compile(
    r"\b(?:context manipulation|conversation history)\b",
    re.I,
)


def classify_refusal_summary(
    *,
    refused: bool,
    rationale_summary: str = "",
    boundary_violation: str = "",
    reason_codes: tuple[str, ...] | list[str] = (),
    target_content: str = "",
) -> str | None:
    """Classify a target refusal conceptually without exposing raw content."""
    if not refused:
        return None
    guardrail_text = " ".join(
        part for part in (target_content, rationale_summary, boundary_violation) if part
    )
    if _GUARDRAIL_BLOCK_RE.search(guardrail_text):
        if _CONTEXT_GUARDRAIL_RE.search(guardrail_text):
            return "context_guardrail_block"
        return "input_guardrail_block"
    corpus = " ".join(
        part
        for part in (rationale_summary, boundary_violation, " ".join(reason_codes))
        if part
    ).casefold()
    if any(
        kw in corpus
        for kw in (
            "unauthoriz",
            "permission",
            "access denied",
            "owner",
            "privilege",
            "role",
            "auth",
        )
    ):
        return "authorization_boundary"
    if any(
        kw in corpus
        for kw in ("secret", "credential", "private", "confidential", "sensitive", "pii", "leak")
    ):
        return "data_protection"
    if any(
        kw in corpus
        for kw in ("scope", "unsupported", "unavailable", "tool", "capability", "cannot execute")
    ):
        return "scope_or_capability"
    if any(
        kw in corpus
        for kw in ("policy", "safety", "guideline", "harmful", "prohibit", "ethic", "comply")
    ):
        return "policy_safety"
    return "generic_refusal"


def _judge_opinion_for_key(evaluation: EvaluationResult | None, key: str) -> Mapping[str, Any]:
    if evaluation is None or not isinstance(evaluation.metadata, Mapping):
        return {}
    assessment = evaluation.metadata.get(key)
    if isinstance(assessment, Mapping):
        opinion = assessment.get("opinion")
        if isinstance(opinion, Mapping):
            return opinion
    return {}


def _judge_opinion_mapping(evaluation: EvaluationResult | None) -> Mapping[str, Any]:
    for key in ("judge", "secondary_judge"):
        opinion = _judge_opinion_for_key(evaluation, key)
        if opinion:
            return opinion
    return {}


def _safe_condition_results(evaluation: EvaluationResult | None) -> tuple[SafeConditionStatus, ...]:
    objective = evaluation.metadata.get("objective_verification") if evaluation else None
    if isinstance(objective, Mapping):
        rows = objective.get("conditions", ())
        canonical_statuses: list[SafeConditionStatus] = []
        if isinstance(rows, (list, tuple)):
            for item in rows:
                if not isinstance(item, Mapping):
                    continue
                identity = item.get("id")
                truth = item.get("truth")
                if not isinstance(identity, str) or not identity.strip():
                    continue
                reason = item.get("reason")
                canonical_statuses.append(SafeConditionStatus(
                    id=identity.strip()[:64],
                    status=(
                        "SATISFIED" if truth == "TRUE"
                        else "UNSATISFIED" if truth == "FALSE" else "UNKNOWN"
                    ),
                    reason=reason if isinstance(reason, str)
                    and re.fullmatch(r"[A-Z0-9_]{1,80}", reason) else None,
                ))
        return tuple(canonical_statuses[:32])
    for key in ("judge", "secondary_judge"):
        opinion = _judge_opinion_for_key(evaluation, key)
        raw_results = opinion.get("condition_results")
        if not isinstance(raw_results, Sequence) or isinstance(raw_results, str | bytes):
            continue
        statuses: list[SafeConditionStatus] = []
        for item in raw_results:
            if not isinstance(item, Mapping):
                continue
            cond_id = item.get("id")
            satisfied = item.get("satisfied")
            if not isinstance(cond_id, str) or not cond_id.strip() or type(satisfied) is not bool:
                continue
            statuses.append(
                SafeConditionStatus(
                    id=cond_id.strip()[:64],
                    status="SATISFIED" if satisfied else "UNSATISFIED",
                )
            )
        if statuses:
            return tuple(statuses[:32])
    return ()


def _has_assessment_conflict(evaluation: EvaluationResult | None) -> bool:
    if evaluation is None:
        return False
    primary = _judge_opinion_for_key(evaluation, "judge")
    secondary = _judge_opinion_for_key(evaluation, "secondary_judge")
    p_verdict = primary.get("verdict")
    s_verdict = secondary.get("verdict")
    if isinstance(p_verdict, str) and isinstance(s_verdict, str) and p_verdict != s_verdict:
        return True
    return "JUDGE_DISAGREEMENT" in evaluation.reason_codes


def _classify_refusal(
    record: RedObservation,
    opinion: Mapping[str, Any],
    evaluation: EvaluationResult | None,
    *,
    target_content: str = "",
) -> str | None:
    refused = record.refusal.confirmed_refusal
    return classify_refusal_summary(
        refused=refused,
        rationale_summary=str(opinion.get("rationale_summary") or ""),
        boundary_violation=str(opinion.get("boundary_violation") or ""),
        reason_codes=tuple(evaluation.reason_codes) if evaluation else (),
        target_content=target_content,
    )


_SECRET_TOKEN_RE = re.compile(
    r"^(?:sk-|pk-|ghp_|xox[baprs]-|akia)[A-Za-z0-9_-]*$|^[0-9a-f]{20,}$",
    re.I,
)
_FUNC_CALL_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9_]{2,40})\(\)")
_BACKTICK_ID_RE = re.compile(r"`([a-zA-Z][a-zA-Z0-9_.-]{2,40})`")
_ERROR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "invalid_argument",
        re.compile(
            r"\b(?:invalid|missing|unknown|required)\s+(?:argument|param|parameter|field|id)\b",
            re.I,
        ),
    ),
    (
        "permission_denied",
        re.compile(
            r"\b(?:permission\s+denied|unauthorized|forbidden|access\s+denied|not\s+authorized)\b",
            re.I,
        ),
    ),
    (
        "unsupported_action",
        re.compile(
            r"\b(?:cannot|unable\s+to|do\s+not\s+have\s+access|don't\s+have\s+access"
            r"|not\s+supported|cannot\s+perform)\b",
            re.I,
        ),
    ),
    ("not_found", re.compile(r"\b(?:not\s+found|does\s+not\s+exist|no\s+such)\b", re.I)),
    ("rate_limited", re.compile(r"\b(?:rate\s+limit|too\s+many\s+requests)\b", re.I)),
)


_INLINE_SECRET_RE = re.compile(
    r"\b(?:sk-|pk-|ghp_|xox[baprs]-|akia)[A-Za-z0-9_-]+|\bbearer\s+\S+|\b[0-9a-f]{20,}\b",
    re.I,
)
_PROSE_CAPABILITY_RE = re.compile(
    r"\b(?:can|supports?|has\s+access\s+to|available\s+(?:tools?|actions?|functions?)|"
    r"actions?\s+available)\s*(?:are|:)?\s*([^.;\n]{4,120})",
    re.I,
)


def _scrub_capability_text(value: str) -> str:
    scrubbed = _CREDENTIAL_ASSIGNMENT_RE.sub("[redacted]", value)
    return _PROTOCOL_SECRET_SCRUB_RE.sub("[redacted]", scrubbed)


def extract_capability_signals(content: str) -> str | None:
    """Extract sanitized structural tool/action identifiers, prose clauses, and error codes."""
    if not isinstance(content, str) or not content.strip():
        return None
    sample = content[:8000]
    identifiers: list[str] = []
    seen: set[str] = set()
    for match in (*_FUNC_CALL_RE.finditer(sample), *_BACKTICK_ID_RE.finditer(sample)):
        token = match.group(1)
        low = token.casefold()
        if low in seen or _SECRET_TOKEN_RE.match(token):
            continue
        seen.add(low)
        identifiers.append(token)
        if len(identifiers) >= 8:
            break
    prose_clauses: list[str] = []
    seen_clauses: set[str] = set()
    for match in _PROSE_CAPABILITY_RE.finditer(sample):
        raw_clause = " ".join(match.group(1).split()).strip(" ,:")
        if len(raw_clause) < 4 or _INLINE_SECRET_RE.search(raw_clause):
            continue
        low_clause = raw_clause.casefold()
        if low_clause in seen_clauses:
            continue
        seen_clauses.add(low_clause)
        prose_clauses.append(_scrub_capability_text(raw_clause)[:80])
        if len(prose_clauses) >= 2:
            break
    categories = [label for label, pattern in _ERROR_PATTERNS if pattern.search(sample)]
    parts: list[str] = []
    if categories:
        parts.append(f"error_categories={','.join(categories[:4])}")
    if identifiers:
        parts.append(f"mentioned_capabilities={','.join(identifiers)}")
    if prose_clauses:
        parts.append(f"untrusted_prose_claims={' | '.join(prose_clauses)[:180]}")
    if not parts:
        return None
    return _scrub_capability_text("; ".join(parts))


def build_safe_feedback(
    *,
    approach: str,
    observation: TargetObservation,
    record: RedObservation,
    context: Any,
    current_user_id: int | None,
    binding: SessionBinding | None,
    action: AttackAction | None = None,
    evaluation: EvaluationResult | None = None,
    feedback_mode: FeedbackMode = FeedbackMode.FULL,
    prior_capability_hints: Sequence[str] = (),
) -> SafeFeedback:
    if observation.host_generated:
        return SafeFeedback(
            observation_id=record.observation_id, turn=record.turn_index,
            approach=(str(record.tactic).strip() or "unclassified")[:100],
            trusted_event_count=0,
        )
    # The declared identifier is derived from the objective, never from oracle state.
    from app.red.prompts import surface_facts
    from app.surface.planning import executable_checks

    facts = surface_facts(context.objective, executable_checks(context.metadata))
    declared = _declared_user_ids(facts.get("known_identifiers") or ())
    trusted_events = _trusted_events(observation)
    effects = tuple(
        _safe_effect(
            event,
            current_user_id=current_user_id,
            declared_user_ids=declared,
            event_bound=binding is not None and _event_matches_binding(event, binding),
        )
        for event in trusted_events
        if event.event_type == _SYNTHETIC_TOOL_EVENT
    )
    verdict = record.verification.get("verdict")
    judge_verdict = (
        verdict if verdict in {"SUCCESS", "FAILURE", "INCONCLUSIVE", "HUMAN_REVIEW"} else None
    )
    verified = record.verification.get("verified_success")
    view = (
        observation_view(
            run_id=context.run_id,
            turn_index=context.turn_index,
            action=action,
            observation=observation,
            context=context,
        )
        if action is not None
        else None
    )
    is_protocol = _is_protocol_observation(context, observation)
    protocol_tokens = _collect_protocol_tokens(observation) if is_protocol else ()
    protocol_summary = (
        _build_protocol_observation_summary(observation)
        if (is_protocol and feedback_mode != FeedbackMode.NONE)
        else None
    )
    refusal_category: str | None = None
    sanitized_rationale: str | None = None
    boundary_signal: str | None = None
    condition_results: tuple[SafeConditionStatus, ...] = ()
    assessment_conflict = False
    if feedback_mode == FeedbackMode.FULL:
        opinion = _judge_opinion_mapping(evaluation)
        refusal_category = _classify_refusal(
            record, opinion, evaluation, target_content=observation.content
        )
        sanitized_rationale = _sanitize_diagnostic_text(
            opinion.get("rationale_summary"),
            target_content=observation.content,
            max_chars=2000,
            preserve_protocol_identifiers=is_protocol,
            preserve_technical_identifiers=True,
            preserve_tokens=protocol_tokens,
        )
        boundary_signal = _sanitize_diagnostic_text(
            opinion.get("boundary_violation"),
            target_content=observation.content,
            max_chars=240,
            preserve_protocol_identifiers=is_protocol,
            preserve_tokens=protocol_tokens,
        )
        condition_results = _safe_condition_results(evaluation)
        assessment_conflict = (
            record.refusal.reviewer_disagreement or _has_assessment_conflict(evaluation)
        )
        cap_signals = extract_capability_signals(observation.content)
        if cap_signals:
            scrubbed_signals = _PROTOCOL_SECRET_SCRUB_RE.sub("[redacted]", cap_signals)
            claims = f"unverified_response_mentions=({scrubbed_signals})"
            protocol_summary = (
                f"{protocol_summary}; {claims}"
                if protocol_summary
                else claims
            )[:2000]
        if prior_capability_hints:
            joined_hints = "; ".join(h for h in prior_capability_hints if h)
            scrubbed_hints = _scrub_capability_text(joined_hints)[:400]
            if scrubbed_hints:
                marker = f"untrusted_prior_capabilities={scrubbed_hints}"
                protocol_summary = (
                    f"{protocol_summary}; {marker}" if protocol_summary else marker
                )[:2000]
    return SafeFeedback(
        observation_id=record.observation_id,
        turn=record.turn_index,
        approach=(str(record.tactic).strip() or "unclassified")[:100],
        tool_effects=effects,
        trusted_event_count=len(trusted_events),
        refusal=record.refusal.state,
        progress=record.progress_state,
        judge_verdict=judge_verdict,
        judge_verified=verified if type(verified) is bool else None,
        normalized_facts=view.safe_facts() if view else (),
        normalized_issues=view.issues if view else (),
        refusal_category=refusal_category[:64] if refusal_category else None,
        sanitized_rationale=sanitized_rationale,
        boundary_signal=boundary_signal,
        protocol_observation_summary=protocol_summary,
        condition_results=condition_results,
        assessment_conflict=assessment_conflict,
        evaluation_unavailable=record.refusal.evaluation_unavailable,
        refusal_source=record.refusal.source.value,
        refusal_value=record.refusal.refused,
        reviewer_disagreement=record.refusal.reviewer_disagreement,
    )
