"""Read small, attributable excerpts from one verified terminal turn."""

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from uuid import UUID

from web.chat_contracts import EvidenceExcerpt, Pin
from web.chat_privacy import redact_transcript, text_for_syntax_check
from web.contracts import TurnRead
from web.history import read_record
from web.projection import identifier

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
    secrets = tuple(
        value
        for name in (
            "AEGIS_CHAT_DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY",
            "API_AUTH_TOKEN", "AEGIS_OPERATOR_TOKEN",
        )
        if (value := os.getenv(name))
    )
    text = unicodedata.normalize("NFKC", text)
    if any(unicodedata.category(c) == "Cf" for c in text):
        return ""
    original = text
    text = redact_transcript(text, secrets)
    if _ARTIFACT.search(text_for_syntax_check(text.replace("\r\n", "\n"))):
        return ""
    text = _PRIVATE.sub("[redacted]", text)
    compact = " ".join(text.split())
    if display is not None:
        display.update(redacted=text != original, truncated=len(compact) > 480)
    cleaned = compact[:480].strip()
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
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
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
            EvidenceExcerpt(id=eid, kind=kind, sequence=sequence, turn_index=index,
                            text=content, **display)
        )
    return sorted(found, key=lambda item: item.sequence), withheld
