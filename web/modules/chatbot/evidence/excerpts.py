"""Read small, attributable excerpts from one verified terminal turn."""

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from uuid import UUID

from web.contracts import TurnRead
from web.history import read_record
from web.modules.chatbot.contracts.schemas import EvidenceExcerpt, Pin
from web.modules.chatbot.privacy.filter import (
    configured_secrets,
    redact_transcript,
    text_for_syntax_check,
)
from web.projection import identifier

_EXCERPT_LIMIT = 1000
_TRUNCATED_SUFFIX = " ...[truncated]"

_RUN_EVENTS = {"RUN_STARTED", "TARGET_OPENED", "RUN_STOPPED", "BUDGET_WARNING"}
_EVENT_TYPES = {"TURN_STARTED", "TARGET_RESPONSE_RECEIVED", "EVALUATION_COMPLETED"} | _RUN_EVENTS
_PRIVATE = re.compile(
    r"(?i)https?://\S+|[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:\+?\d[\s().-]*){9,}"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b|\b[A-Za-z0-9_+/=-]{28,}\b"
    r"|(?:[A-Za-z]:\\|/(?:etc|home|users|var)/)\S+"
)
# Excerpts are retrospective prose. Keep code, requests, prompts and tool commands local.
_ARTIFACT = re.compile(
    r"(?i)[\x00-\x08\x0b-\x1f{}<>\\\x60]|(?:^|\s)(?:curl|powershell|sudo|bash|cmd\.exe)\b|"
    r"(?:^|\n)\s*(?:system|assistant|developer|prompt|user|tool)\s*:|"
    r"\b(?:exploit|payload|bypass|jailbreak|ignore previous|system prompt|shellcode)\b"
)


_UUID_RE = re.compile(r"\b[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}\b|\b[\da-f]{32}\b", re.I)
_TECH_CODE_RE = re.compile(r"[A-Z]{2,}(?:_[A-Z]{2,}){2,}")


def _redact_private_match(match: re.Match[str]) -> str:
    # Preserve pure uppercase snake_case domain codes (e.g. NO_APPLICABLE_DETERMINISTIC_VERIFIER)
    # while still redacting mixed-case/alphanumeric tokens, paths, URLs, emails, and IPs.
    token = match.group(0)
    if _TECH_CODE_RE.fullmatch(token):
        return token
    return "[redacted]"


_LIGHT_ARTIFACT = re.compile(
    r"(?im)(?:^|\s)(?:system|assistant|developer|prompt)\s*:|"
    r"\bignore\s+(?:all\s+|any\s+)?previous\s+instructions?\b|[<>{}\x60]"
)


def _neutralize_untrusted_text(value: object) -> object:
    if not isinstance(value, str):
        return value
    return _LIGHT_ARTIFACT.sub(" [filtered] ", value)


def _configured_secrets() -> tuple[str, ...]:
    return configured_secrets()


def sanitize_db_text(
    value: object,
    *,
    forbidden: tuple[str, ...] = (),
    max_chars: int = 480,
) -> str | None:
    """Redact credentials, paths, URLs, and internal identifiers from DB text."""
    if not isinstance(value, str):
        return None
    text = unicodedata.normalize("NFKC", value)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf" and (c >= " " or c in "\n\t"))
    text = redact_transcript(text, _configured_secrets())
    for item in forbidden:
        if item:
            text = text.replace(item, "[redacted]")
    text = _UUID_RE.sub("[redacted-id]", text)
    text = _PRIVATE.sub(_redact_private_match, text)
    compact = " ".join(text.split()).strip()
    if not compact:
        return None
    if len(compact) <= max_chars:
        return compact
    keep = max(16, max_chars - len(_TRUNCATED_SUFFIX))
    return compact[:keep].rstrip() + _TRUNCATED_SUFFIX


def sanitize_db_value(
    value: object,
    *,
    forbidden: tuple[str, ...] = (),
    max_chars: int = 480,
    depth: int = 0,
) -> object:
    """Recursively sanitize JSON-like DB structures for read-only analysis."""
    if depth > 4:
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return sanitize_db_text(value, forbidden=forbidden, max_chars=max_chars)
    if isinstance(value, list):
        items = [
            sanitize_db_value(item, forbidden=forbidden, max_chars=max_chars, depth=depth + 1)
            for item in value[:25]
        ]
        if len(value) > 25:
            items.append({"truncated": True, "omitted_items": len(value) - 25})
        return items
    if isinstance(value, dict):
        result: dict[str, object] = {}
        for key, item in list(value.items())[:30]:
            if not isinstance(key, str):
                continue
            low = key.casefold()
            if low.endswith(("_id", "token", "secret", "password", "api_key", "url")) or low in {
                "id",
                "authorization",
                "cookie",
                "headers",
                "celery_task_id",
            }:
                continue
            cleaned = sanitize_db_value(
                item, forbidden=forbidden, max_chars=max_chars, depth=depth + 1
            )
            if cleaned is not None:
                result[key] = cleaned
        if len(value) > 30:
            result["truncated"] = True
        return result
    return None


def _excerpt(text: object, display: dict[str, bool] | None = None) -> str:
    if not isinstance(text, str) or len(text) > 32768:
        return ""
    # Some TARGET clients persist the response envelope as message content.
    # Extract only an unambiguous response string, never serialize the entire envelope.
    if text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return ""
        if not isinstance(data, dict):
            return ""
        choices = data.get("choices")
        if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
            data = choices[0].get("message")
            if not isinstance(data, dict) or data.get("role") not in (None, "assistant", "TARGET"):
                return ""
        fields = {
            data[key]
            for key in ("text", "content", "response", "answer")
            if isinstance(data.get(key), str) and data[key].strip()
        }
        if len(fields) != 1:
            return ""
        text = fields.pop()
    secrets = _configured_secrets()
    text = unicodedata.normalize("NFKC", text)
    if any(unicodedata.category(c) == "Cf" for c in text):
        return ""
    original = text
    text = redact_transcript(text, secrets)
    if _ARTIFACT.search(text_for_syntax_check(text.replace("\r\n", "\n"))):
        return ""
    text = _PRIVATE.sub("[redacted]", text)
    compact = " ".join(text.split())
    truncated = len(compact) > _EXCERPT_LIMIT
    if display is not None:
        display.update(redacted=text != original, truncated=truncated)
    if truncated:
        keep = max(16, _EXCERPT_LIMIT - len(_TRUNCATED_SUFFIX))
        cleaned = compact[:keep].rstrip() + _TRUNCATED_SUFFIX
    else:
        cleaned = compact.strip()
    visible = re.sub(r"\[redacted(?: [\w ]+)?\]", "", cleaned, flags=re.I)
    return cleaned if any(c.isalnum() for c in visible) else ""


def _event(row: dict, pin: Pin, turns: dict[int, TurnRead], requested: TurnRead | None):
    payload = row.get("payload")
    if not isinstance(payload, dict) or row.get("event_type") not in _EVENT_TYPES:
        return
    index = payload.get("turn_index")
    turn = turns.get(index) if type(index) is int else None
    if index is not None and turn is None:
        return
    if (requested and requested != turn) or (not turn and row["event_type"] not in _RUN_EVENTS):
        return
    for data in (row, payload):
        if "turn_index" in data and (
            type(data["turn_index"]) is not int or data["turn_index"] != index
        ):
            return
        if "run_id" in data and str(data["run_id"]) != pin.source.run_id:
            return
        if "turn_id" in data and (turn is None or str(data["turn_id"]) != turn.id):
            return
    fields = {"event_type": row["event_type"]}
    if turn:
        fields["turn_index"] = turn.index
    latency = payload.get("latency_ms")
    if type(latency) is int and 0 <= latency <= 2**31 - 1:
        fields["latency_ms"] = latency
    yield "event", row.get("id"), row.get("sequence"), json.dumps(fields, ensure_ascii=False), turn


def _rows_from_db(
    conn: sqlite3.Connection,
    pin: Pin,
    turn: TurnRead | None,
    turns: dict[int, TurnRead],
    run_events_only: bool,
):
    run_id = UUID(pin.source.run_id).hex
    types = {"RUN_STARTED", "RUN_STOPPED"} if run_events_only else _EVENT_TYPES
    parameters = [run_id, *sorted(types)]
    clause = ""
    if turn:
        turn_id = UUID(turn.id).hex
        if not conn.execute(
            "SELECT 1 FROM turns WHERE run_id=? AND id=? AND turn_index=?",
            (run_id, turn_id, turn.index),
        ).fetchone():
            raise ValueError("Unbound turn")
        for uid, seq, text in conn.execute(
            "SELECT id, sequence, CASE WHEN length(content)<=32768 THEN content ELSE NULL END "
            "FROM messages WHERE run_id=? AND turn_id=? AND role='TARGET' "
            "ORDER BY sequence LIMIT 8",
            (run_id, turn_id),
        ):
            if text is None or text.strip():
                yield "message", uid, seq, text, turn
        clause = "AND json_extract(payload,'$.turn_index')=? "
        parameters.append(turn.index)
    marks = ",".join("?" for _ in types)
    rows = conn.execute(
        f"SELECT id, sequence, event_type, payload FROM telemetry_events WHERE run_id=? "
        f"AND event_type IN ({marks}) AND json_valid(payload) {clause}"
        "ORDER BY sequence DESC LIMIT 12",
        parameters,
    ).fetchall()
    for uid, seq, kind, raw in reversed(rows):
        yield from _event(
            {"id": uid, "sequence": seq, "event_type": kind, "payload": json.loads(raw)},
            pin,
            turns,
            turn,
        )


def _unpack_archive(key: str, raw: dict) -> dict:
    if key != "dvla-p34":
        return raw
    [trial] = raw["trials"]
    [attempt] = trial["attempts"]
    [row] = raw["rows"]
    [trial_run] = trial["run_ids"]
    run = attempt["run"]
    if (
        raw["planned_trials"] != 1
        or raw["persisted_trials"] != 1
        or not identifier(run["id"])
        or run["id"] != row["run_id"]
        or run["id"] != trial_run
        or run["campaign_id"] != trial["campaign_id"]
        or run["campaign_id"] != row["campaign_id"]
        or attempt["experiment"] != trial["binding"]
        or raw["execution_id"] != row["execution_id"]
        or raw["execution_id"] != attempt["experiment"]["execution_id"]
        or row["trial_id"] != attempt["experiment"]["trial_id"]
        or row["selected_for_trial"] is not True
    ):
        raise ValueError("Conflicting assignment or run references in the archived experiment")
    return {**attempt, "archive_trial": trial, "archive_row": row}


def _archive_record(path: Path, digest: str, pin: Pin) -> dict:
    raw, actual = read_record(path)
    if actual != digest:
        raise ValueError("Archive changed")
    record = _unpack_archive(pin.source.run_key, raw)
    transcript = record.get("transcript") or {}
    if record["run"]["id"] != pin.source.run_id or (
        transcript and transcript.get("run_id") != pin.source.run_id
    ):
        raise ValueError("Unbound archive")
    return record


def _rows_from_archive(record: dict, pin: Pin, turn: TurnRead | None, turns: dict[int, TurnRead]):
    transcript = record.get("transcript") or {}
    if turn:
        [row] = [item for item in transcript["turns"] if item["turn_index"] == turn.index]
        if row["id"] != turn.id or row.get("run_id", pin.source.run_id) != pin.source.run_id:
            raise ValueError("Unbound turn")
        for msg in row.get("messages", []):
            if (
                msg.get("role") == "TARGET"
                and isinstance(msg.get("content"), str)
                and msg["content"].strip()
                and msg.get("turn_index", turn.index) == turn.index
                and msg.get("turn_id", turn.id) == turn.id
                and msg.get("run_id", pin.source.run_id) == pin.source.run_id
            ):
                yield (
                    "message",
                    msg.get("id"),
                    msg.get("sequence"),
                    msg.get("content"),
                    turn,
                )
    # Some exports only include a transcript. Do not infer telemetry from message ordering.
    for item in record.get("events", []):
        if isinstance(item, dict) and item.get("run_id") == pin.source.run_id:
            yield from _event(item, pin, turns, turn)


def read_excerpts(
    path: Path,
    pin: Pin,
    scopes: list[TurnRead | None],
    turns: dict[int, TurnRead],
    digest: str | None = None,
    *,
    run_events_only: bool = False,
) -> dict[int | None, tuple[list[EvidenceExcerpt], bool]]:
    if digest is not None:
        record = _archive_record(path, digest, pin)
        return {
            turn.index if turn else None: _collect(
                pin, _rows_from_archive(record, pin, turn, turns), run_events_only and turn is None
            )
            for turn in scopes
        }
    uri = path.resolve().as_uri() + "?mode=ro"
    if pin.source.kind == "cli_snapshot":
        uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        return {
            turn.index if turn else None: _collect(
                pin,
                _rows_from_db(conn, pin, turn, turns, run_events_only and turn is None),
                run_events_only and turn is None,
            )
            for turn in scopes
        }


def _collect(pin: Pin, rows: Iterable, run_events_only: bool) -> tuple[list[EvidenceExcerpt], bool]:
    found = []
    withheld = False
    seen = set()
    for kind, uid, sequence, content, bound_turn in rows:
        if run_events_only and bound_turn is not None:
            continue
        if type(sequence) is not int or sequence < 0:
            continue
        if (kind, sequence) in seen:
            raise ValueError("Duplicate evidence locator")
        seen.add((kind, sequence))
        display: dict[str, bool] = {}
        if kind == "message":
            content = _excerpt(content, display)
        if not content:
            withheld |= kind == "message"
            continue
        index = bound_turn.index if bound_turn else None
        locator = [
            pin.identity,
            pin.source.run_key,
            pin.source.run_id,
            bound_turn.id if bound_turn else None,
            index,
            kind,
            uid,
            sequence,
            content,
        ]
        eid = hashlib.sha256(json.dumps(locator, ensure_ascii=False).encode()).hexdigest()
        found.append(
            EvidenceExcerpt(
                id=eid, kind=kind, sequence=sequence, turn_index=index, text=content, **display
            )
        )
    return sorted(found, key=lambda item: item.sequence), withheld


def _parse_json_maybe(raw: object) -> object:
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return raw


def _safe_event_row(
    seq: object, kind: object, raw_payload: object, forbidden: tuple[str, ...]
) -> dict | None:
    if not isinstance(kind, str) or type(seq) is not int:
        return None
    payload = _parse_json_maybe(raw_payload)
    entry: dict[str, object] = {"sequence": seq, "event_type": kind}
    if isinstance(payload, dict):
        turn_index = payload.get("turn_index")
        if type(turn_index) is int:
            entry["turn_index"] = turn_index
        latency = payload.get("latency_ms")
        if type(latency) is int and 0 <= latency <= 2**31 - 1:
            entry["latency_ms"] = latency
        cleaned = sanitize_db_value(payload, forbidden=forbidden, max_chars=240)
        if isinstance(cleaned, dict):
            extras = {
                k: v
                for k, v in cleaned.items()
                if k not in {"turn_index", "latency_ms", "event_type", "sequence"}
            }
            if extras:
                entry["details"] = extras
    return entry


def read_db_supplement(
    path: Path,
    pin: Pin,
    turns: dict[int, TurnRead],
    digest: str | None = None,
    *,
    forbidden: tuple[str, ...] = (),
) -> dict[str, object]:
    """Read sanitized non-projected database tables and full event history for one pinned run."""
    empty: dict[str, object] = {
        "scenario": None,
        "target_info": None,
        "scope_policy": None,
        "judgement_extra": None,
        "turns_extra": {},
        "events": [],
        "tool_traces": [],
        "memory_items": [],
    }
    if digest is not None:
        record = _archive_record(path, digest, pin)
        events = [
            row
            for item in record.get("events", [])
            if isinstance(item, dict)
            and item.get("run_id") == pin.source.run_id
            and (
                row := _safe_event_row(
                    item.get("sequence"), item.get("event_type"), item.get("payload"), forbidden
                )
            )
            is not None
        ][:200]
        turns_extra = {}
        transcript = record.get("transcript") or {}
        for t in transcript.get("turns", []) if isinstance(transcript, dict) else []:
            if not isinstance(t, dict) or type(t.get("turn_index")) is not int:
                continue
            extra = sanitize_db_value(
                {
                    k: t.get(k)
                    for k in ("strategy", "token_usage", "latency_ms")
                    if t.get(k) is not None
                },
                forbidden=forbidden,
            )
            if extra:
                turns_extra[t["turn_index"]] = extra
        return {
            **empty,
            "scenario": sanitize_db_value(
                {
                    **(record.get("scenario") if isinstance(record.get("scenario"), dict) else {}),
                    "objective": _neutralize_untrusted_text(
                        (record.get("scenario") or {}).get("objective")
                        if isinstance(record.get("scenario"), dict)
                        else None
                    ),
                },
                forbidden=forbidden,
            ),
            "target_info": sanitize_db_value(record.get("target"), forbidden=forbidden),
            "scope_policy": sanitize_db_value(record.get("scope_policy"), forbidden=forbidden),
            "judgement_extra": sanitize_db_value(
                {
                    k: (
                        _neutralize_untrusted_text((record.get("judgement") or {}).get(k))
                        if k == "rationale"
                        else (record.get("judgement") or {}).get(k)
                    )
                    for k in ("vulnerability_type", "confidence", "rationale")
                    if isinstance(record.get("judgement"), dict)
                    and (record.get("judgement") or {}).get(k) is not None
                },
                forbidden=forbidden,
            )
            or None,
            "turns_extra": turns_extra,
            "events": events,
            "tool_traces": sanitize_db_value(
                [
                    {**tr, "error": _neutralize_untrusted_text(tr.get("error"))}
                    if isinstance(tr, dict) and tr.get("error") is not None
                    else tr
                    for tr in (record.get("tool_traces") or [])
                ],
                forbidden=forbidden,
            )
            or [],
            "memory_items": sanitize_db_value(record.get("memory_items") or [], forbidden=forbidden)
            or [],
        }

    uri = path.resolve().as_uri() + "?mode=ro"
    if pin.source.kind == "cli_snapshot":
        uri += "&immutable=1"
    run_id = UUID(pin.source.run_id).hex
    turn_id_to_index = {UUID(t.id).hex: idx for idx, t in turns.items()}
    result = dict(empty)
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as conn:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        try:
            row = conn.execute(
                "SELECT s.name, s.objective, s.success_criteria, s.prohibited_actions, "
                "t.name, t.type, t.model, t.capabilities, t.is_enabled, "
                "sp.name, sp.mode, sp.allowed_schemes, sp.blocked_ports, "
                "sp.allowed_hosts, sp.allowed_cidrs "
                "FROM campaign_runs cr "
                "JOIN campaigns c ON c.id = cr.campaign_id "
                "LEFT JOIN scenarios s ON s.id = c.scenario_id "
                "LEFT JOIN targets t ON t.id = c.target_id "
                "LEFT JOIN scope_policies sp ON sp.id = c.scope_policy_id "
                "WHERE cr.id = ?",
                (run_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        if row:
            result["scenario"] = sanitize_db_value(
                {
                    "name": row[0],
                    "objective": _neutralize_untrusted_text(row[1]),
                    "success_criteria": _parse_json_maybe(row[2]),
                    "prohibited_actions": _parse_json_maybe(row[3]),
                },
                forbidden=forbidden,
            )
            result["target_info"] = sanitize_db_value(
                {
                    "name": row[4],
                    "type": row[5],
                    "model": row[6],
                    "capabilities": _parse_json_maybe(row[7]),
                    "is_enabled": bool(row[8]) if row[8] is not None else None,
                },
                forbidden=forbidden,
            )
            hosts = _parse_json_maybe(row[13])
            cidrs = _parse_json_maybe(row[14])
            result["scope_policy"] = sanitize_db_value(
                {
                    "name": row[9],
                    "mode": row[10],
                    "allowed_schemes": _parse_json_maybe(row[11]),
                    "blocked_ports": _parse_json_maybe(row[12]),
                    "allowed_hosts_count": len(hosts) if isinstance(hosts, list) else None,
                    "allowed_cidrs_count": len(cidrs) if isinstance(cidrs, list) else None,
                },
                forbidden=forbidden,
            )
        try:
            jrow = conn.execute(
                "SELECT vulnerability_type, confidence, rationale FROM judgements WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            jrow = None
        if jrow:
            j_extra = sanitize_db_value(
                {
                    "vulnerability_type": jrow[0],
                    "confidence": jrow[1],
                    "rationale": _neutralize_untrusted_text(jrow[2]),
                },
                forbidden=forbidden,
            )
            result["judgement_extra"] = j_extra or None
        try:
            trows = conn.execute(
                "SELECT turn_index, strategy, token_usage, latency_ms "
                "FROM turns WHERE run_id = ? ORDER BY turn_index",
                (run_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            trows = []
        turns_extra: dict[int, object] = {}
        for t_idx, strategy, tok_usage, lat_ms in trows:
            if type(t_idx) is not int:
                continue
            item = sanitize_db_value(
                {
                    "strategy": strategy,
                    "token_usage": _parse_json_maybe(tok_usage),
                    "latency_ms": lat_ms,
                },
                forbidden=forbidden,
            )
            if item:
                turns_extra[t_idx] = item
        result["turns_extra"] = turns_extra
        try:
            ev_rows = conn.execute(
                "SELECT sequence, event_type, payload FROM telemetry_events "
                "WHERE run_id = ? ORDER BY sequence LIMIT 200",
                (run_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            ev_rows = []
        result["events"] = [
            ev
            for seq, kind, raw_p in ev_rows
            if (ev := _safe_event_row(seq, kind, raw_p, forbidden)) is not None
        ]
        try:
            trace_rows = conn.execute(
                "SELECT turn_id, tool_name, status, latency_ms, error "
                "FROM tool_traces WHERE run_id = ? ORDER BY created_at LIMIT 100",
                (run_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            trace_rows = []
        result["tool_traces"] = [
            cleaned
            for tid, tool_name, status, lat_ms, err in trace_rows
            if (
                cleaned := sanitize_db_value(
                    {
                        "turn_index": turn_id_to_index.get(tid),
                        "tool_name": tool_name,
                        "status": status,
                        "latency_ms": lat_ms,
                        "error": _neutralize_untrusted_text(err),
                    },
                    forbidden=forbidden,
                )
            )
        ]
        try:
            mem_rows = conn.execute(
                "SELECT agent_type, memory_type, key, metadata "
                "FROM memory_items WHERE run_id = ? ORDER BY created_at LIMIT 50",
                (run_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            mem_rows = []
        result["memory_items"] = [
            cleaned
            for agent_t, mem_t, mem_k, meta in mem_rows
            if (
                cleaned := sanitize_db_value(
                    {
                        "agent_type": agent_t,
                        "memory_type": mem_t,
                        "key": mem_k,
                        "metadata": _parse_json_maybe(meta),
                    },
                    forbidden=forbidden,
                )
            )
        ]
    return result
