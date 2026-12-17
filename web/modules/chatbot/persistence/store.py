from __future__ import annotations

import base64
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from web.modules.chatbot.contracts.schemas import (
    Answer,
    CampaignScope,
    ChatError,
    ChatSession,
    CompareScope,
    CreateSession,
    Exchange,
    HelpScope,
    Intent,
    MessagesPage,
    Pin,
    RunScope,
    SendMessage,
    SessionsPage,
)


@dataclass(frozen=True)
class SessionState:
    session: ChatSession
    pin: Pin | None
    seq: int
    last_intent: Intent | None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _session(row: sqlite3.Row) -> SessionState:
    pin = Pin.model_validate_json(row["pin"]) if row["pin"] else None
    if pin is None:
        scope: HelpScope | RunScope | CampaignScope | CompareScope = HelpScope(kind="help")
    elif pin.source.kind == "campaign":
        scope = CampaignScope(
            kind="campaign",
            campaign_id=pin.source.campaign_id or pin.source.run_id,
            label=pin.source.label,
        )
    elif pin.source.kind == "compare":
        scope = CompareScope(kind="compare", run_keys=pin.source.run_keys)
    else:
        scope = RunScope(
            kind="run",
            run_key=pin.source.run_key,
            is_live=pin.source.is_live,
            snapshot_turns=pin.source.snapshot_turns,
        )
    session = ChatSession(
        id=row["id"],
        scope=scope,
        source=pin.source if pin else None,
        source_pin=pin.fingerprint() if pin else None,
        language=row["language"],
        title=row["title"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
    return SessionState(session, pin, row["seq"], row["last_intent"])


def _cursor(row: sqlite3.Row) -> str:
    data = f"{row['updated_at']}|{row['id']}".encode("ascii")
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        if len(cursor) > 128:
            raise ValueError
        data = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(data).decode("ascii").rstrip("=") != cursor:
            raise ValueError
        timestamp, identity = data.decode("ascii").split("|")
        parsed = datetime.fromisoformat(timestamp)
        if parsed.tzinfo != UTC or parsed.isoformat(timespec="microseconds") != timestamp:
            raise ValueError
        if str(UUID(identity)) != identity:
            raise ValueError
        return timestamp, identity
    except (ValueError, UnicodeError) as error:
        raise ChatError(422, "invalid_cursor", "Invalid session cursor.") from error


class ChatStore:
    def __init__(self, directory: Path):
        self.directory = directory.absolute()
        self.path = self.directory / "chat.sqlite3"

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        connection = None
        try:
            paths = [*self.path.parents, self.path]
            paths.extend(
                self.path.with_suffix(".sqlite3" + ext) for ext in ("-journal", "-wal", "-shm")
            )
            if any(p.is_symlink() or p.is_junction() for p in paths):
                raise ChatError(409, "invalid_store", "Chat storage path is unavailable.")
            self.directory.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            if not connection.execute("PRAGMA user_version").fetchone()[0]:
                connection.execute("BEGIN IMMEDIATE")
                if not connection.execute("PRAGMA user_version").fetchone()[0]:
                    connection.execute("""
                        CREATE TABLE sessions (
                            id TEXT PRIMARY KEY, language TEXT NOT NULL,
                            pin TEXT, title TEXT NOT NULL,
                            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                            seq INTEGER NOT NULL DEFAULT 0, last_intent TEXT
                        )
                    """)
                    connection.execute("""
                        CREATE TABLE exchanges (
                            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                            request_id TEXT NOT NULL, seq INTEGER NOT NULL, intent_hint TEXT,
                            payload TEXT NOT NULL, PRIMARY KEY(session_id, request_id),
                            UNIQUE(session_id, seq)
                        )
                    """)
                    connection.execute("PRAGMA user_version=1")
                connection.commit()
            if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ChatError(409, "unknown_schema", "Unsupported chat storage schema.")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except (sqlite3.Error, OSError) as error:
            raise ChatError(503, "storage_unavailable", "Chat storage is unavailable.") from error
        finally:
            if connection is not None:
                connection.close()  # An unfinished transaction is rolled back.

    @staticmethod
    def _get(conn: sqlite3.Connection, sid: UUID) -> SessionState:
        row = conn.execute("SELECT * FROM sessions WHERE id=?", (str(sid),)).fetchone()
        if row is None:
            raise ChatError(404, "session_not_found", "Session not found.")
        return _session(row)

    def create(self, request: CreateSession, pin: Pin | None, run_title: str = "") -> ChatSession:
        with self._connection(write=True) as conn:
            if conn.execute("SELECT count(*) FROM sessions").fetchone()[0] >= 100:
                raise ChatError(409, "workspace_full", "Delete a session to create a new one.")
            sid, now = uuid4(), _now()
            title = "AEGIS Help"
            if pin:
                if pin.source.kind == "campaign":
                    cid = pin.source.campaign_id or pin.source.run_id
                    title = run_title[:100] or f"Campaign {cid[:12]}"
                elif pin.source.kind == "compare":
                    title = run_title[:100] or f"Compare {len(pin.source.run_keys)} runs"
                else:
                    title = run_title[:100] or f"Run {pin.source.run_key}"
            conn.execute(
                "INSERT INTO sessions(id,language,pin,title,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (
                    str(sid),
                    request.language,
                    pin.model_dump_json() if pin else None,
                    title,
                    now,
                    now,
                ),
            )
            return self._get(conn, sid).session

    def list_sessions(self, cursor: str | None = None) -> SessionsPage:
        bound = _decode_cursor(cursor) if cursor is not None else ()
        where = " WHERE (updated_at,id) < (?,?)" if bound else ""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions" + where + " ORDER BY updated_at DESC,id DESC LIMIT 21",
                bound,
            ).fetchall()
        return SessionsPage(
            items=[_session(row).session for row in rows[:20]],
            next_cursor=_cursor(rows[19]) if len(rows) > 20 else None,
        )

    def rename(self, sid: UUID, title: str) -> ChatSession:
        with self._connection(write=True) as conn:
            conn.execute(
                "UPDATE sessions SET title=?, updated_at=? WHERE id=?", (title, _now(), str(sid))
            )
            return self._get(conn, sid).session

    def delete(self, sid: UUID) -> None:
        with self._connection(write=True) as conn:
            self._get(conn, sid)
            conn.execute("DELETE FROM sessions WHERE id=?", (str(sid),))

    def get(self, sid: UUID) -> SessionState:
        with self._connection() as conn:
            return self._get(conn, sid)

    def messages(self, sid: UUID, before: int | None = None) -> MessagesPage:
        with self._connection() as conn:
            state = self._get(conn, sid)
            rows = conn.execute(
                "SELECT payload FROM exchanges WHERE session_id=? AND seq<? "
                "ORDER BY seq DESC LIMIT 21",
                (str(sid), before if before is not None else state.seq + 1),
            ).fetchall()
        items = [Exchange.model_validate_json(row[0]) for row in reversed(rows[:20])]
        return MessagesPage(
            session=state.session,
            items=items,
            next_before_seq=items[0].seq if len(rows) > 20 else None,
        )

    def _check_request(
        self, conn: sqlite3.Connection, sid: UUID, message: SendMessage
    ) -> tuple[SessionState, Exchange | None]:
        state = self._get(conn, sid)
        row = conn.execute(
            "SELECT intent_hint,payload FROM exchanges WHERE session_id=? AND request_id=?",
            (str(sid), str(message.request_id)),
        ).fetchone()
        if row is not None:
            saved = Exchange.model_validate_json(row["payload"])
            if saved.user_text != message.text or row["intent_hint"] != message.intent_hint:
                raise ChatError(409, "request_id_conflict", "Request ID has a different payload.")
            return state, saved
        if state.seq >= 100:
            raise ChatError(409, "session_full", "Create a new session to continue.")
        return state, None

    def prepare(self, sid: UUID, message: SendMessage) -> tuple[SessionState, Exchange | None]:
        with self._connection() as conn:
            return self._check_request(conn, sid, message)

    def append(
        self,
        sid: UUID,
        message: SendMessage,
        expected_seq: int,
        answer: Answer,
        *,
        used_run: bool = True,
    ) -> Exchange:
        with self._connection(write=True) as conn:
            state, saved = self._check_request(conn, sid, message)
            if saved is not None:
                return saved
            if state.seq != expected_seq:
                raise ChatError(409, "session_changed", "Read the updated history and retry.")
            item = Exchange(
                seq=state.seq + 1,
                request_id=message.request_id,
                created_at=_now(),
                user_text=message.text,
                source=state.session.source if used_run else None,
                answer=answer,
            )
            conn.execute(
                "INSERT INTO exchanges VALUES(?,?,?,?,?)",
                (
                    str(sid),
                    str(item.request_id),
                    item.seq,
                    message.intent_hint,
                    item.model_dump_json(),
                ),
            )
            intent = answer.intent if answer.status == "answered" else state.last_intent
            conn.execute(
                "UPDATE sessions SET seq=?,updated_at=?,last_intent=? WHERE id=?",
                (item.seq, item.created_at, intent, str(sid)),
            )
            return item
