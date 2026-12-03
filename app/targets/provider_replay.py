"""Durable, transactional replay protection for future provider evidence.

Schema policy
-------------
The ledger is globally unique on request_id and nonce. Provider labels are recorded
but are not a uniqueness namespace. The supported schema is a narrow canonical table:
default ABORT uniqueness, no explicit conflict clauses, no explicit indexes and no
triggers. P3.9.9 provider-scoped and later modified schemas are rejected rather than
migrated.

This is an offline storage primitive. It does not attest provider inference, activate a
production authority, or prove that a future physical provider call was made.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path


class ReplayRejected(ValueError):
    """The same provider identity/nonce/request tuple was already consumed."""


class IncompatibleReplayLedgerSchema(ValueError):
    """The existing replay database does not enforce the supported safe schema."""


@dataclass(frozen=True, slots=True)
class ReplayKey:
    execution_id: str
    run_id: str
    attempt: int
    provider: str
    request_id: str
    nonce: str
    request_sha256: str
    response_sha256: str


CANONICAL_TABLE_SQL = (
    "CREATE TABLE provider_replay ("
    "execution_id TEXT NOT NULL, run_id TEXT NOT NULL, "
    "attempt INTEGER NOT NULL, provider TEXT NOT NULL, "
    "request_id TEXT NOT NULL, nonce TEXT NOT NULL, "
    "request_sha256 TEXT NOT NULL, response_sha256 TEXT NOT NULL, "
    "PRIMARY KEY (execution_id, run_id, attempt, provider, request_id, nonce), "
    "UNIQUE (request_id), UNIQUE (nonce))"
)
INSERT_SQL = (
    "INSERT OR ABORT INTO provider_replay ("
    "execution_id, run_id, attempt, provider, request_id, nonce, "
    "request_sha256, response_sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)
SELECT_SQL = (
    "SELECT execution_id, run_id, attempt, provider, request_id, nonce, "
    "request_sha256, response_sha256 FROM provider_replay "
    "WHERE request_id=? AND nonce=?"
)


def _tokens(sql: str) -> tuple[str, ...]:
    """Case-folded SQL tokens; comments and quoted literals/identifiers are ignored."""
    tokens: list[str] = []
    index = 0
    while index < len(sql):
        char = sql[index]
        if char.isspace():
            index += 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            index = len(sql) if newline < 0 else newline + 1
            continue
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = len(sql) if end < 0 else end + 2
            continue
        if char in {"'", '"', "`"}:
            quote = char
            index += 1
            while index < len(sql):
                if sql[index] == quote:
                    if index + 1 < len(sql) and sql[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if char == "[":
            end = sql.find("]", index + 1)
            index = len(sql) if end < 0 else end + 1
            continue
        if char.isalpha() or char == "_":
            end = index + 1
            while end < len(sql) and (sql[end].isalnum() or sql[end] == "_"):
                end += 1
            tokens.append(sql[index:end].casefold())
            index = end
            continue
        if char in "(),":
            tokens.append(char)
        index += 1
    return tuple(tokens)


CANONICAL_TOKENS = _tokens(CANONICAL_TABLE_SQL)
EXPECTED_COLUMNS = (
    ("execution_id", "TEXT", 1),
    ("run_id", "TEXT", 1),
    ("attempt", "INTEGER", 1),
    ("provider", "TEXT", 1),
    ("request_id", "TEXT", 1),
    ("nonce", "TEXT", 1),
    ("request_sha256", "TEXT", 1),
    ("response_sha256", "TEXT", 1),
)


class ProviderReplayLedger:
    """Atomic SQLite uniqueness across processes and restarts."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def _initialize(self) -> None:
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT type FROM sqlite_master WHERE type='table' AND name='provider_replay'"
            ).fetchone()
            if row is None:
                db.execute(CANONICAL_TABLE_SQL)
                self._validate(db)
                db.commit()
                return
            self._validate(db)
            db.commit()
        except IncompatibleReplayLedgerSchema:
            db.rollback()
            raise
        except sqlite3.Error as exc:
            db.rollback()
            raise IncompatibleReplayLedgerSchema(
                "Replay ledger schema cannot be validated"
            ) from exc
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _validate(db: sqlite3.Connection) -> None:
        """Validate canonical SQL, columns, triggers and effective global uniqueness."""
        table = db.execute(
            "SELECT type, sql FROM sqlite_master WHERE type='table' AND name='provider_replay'"
        ).fetchone()
        if table is None or table[0] != "table" or not isinstance(table[1], str):
            raise IncompatibleReplayLedgerSchema("Replay ledger table is missing or malformed")
        if _tokens(table[1]) != CANONICAL_TOKENS:
            raise IncompatibleReplayLedgerSchema(
                "Replay ledger table SQL is not the supported ordered canonical schema; "
                "global UNIQUE(request_id) and UNIQUE(nonce) are required"
            )
        columns = db.execute("PRAGMA table_info(provider_replay)").fetchall()
        actual = tuple(
            (str(row[1]), str(row[2]).upper(), row[3]) for row in columns
        )
        if actual != EXPECTED_COLUMNS:
            raise IncompatibleReplayLedgerSchema(
                "Replay ledger columns do not match the ordered current contract"
            )
        if db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'").fetchone()[0]:
            raise IncompatibleReplayLedgerSchema("Replay ledger triggers are unsupported")
        explicit_indexes = db.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type='index' AND tbl_name='provider_replay' AND sql IS NOT NULL"
        ).fetchone()[0]
        if explicit_indexes:
            raise IncompatibleReplayLedgerSchema(
                "Replay ledger explicit indexes are unsupported"
            )
        unique_columns: set[tuple[str, ...]] = set()
        for index in db.execute("PRAGMA index_list(provider_replay)").fetchall():
            if len(index) < 5 or index[2] != 1 or index[4] != 0:
                continue
            name = index[1]
            if not isinstance(name, str) or not name:
                continue
            info = db.execute(f'PRAGMA index_xinfo("{name}")').fetchall()
            keyed = [item for item in info if len(item) > 5 and item[5] == 1]
            names = tuple(str(item[2]) for item in keyed if item[2] is not None)
            if (
                len(keyed) == 1
                and len(names) == 1
                and str(keyed[0][4]).upper() == "BINARY"
            ):
                unique_columns.add(names)
        if ("request_id",) not in unique_columns or ("nonce",) not in unique_columns:
            raise IncompatibleReplayLedgerSchema(
                "Replay ledger must enforce global UNIQUE(request_id) and UNIQUE(nonce)"
            )

    def claim(self, key: ReplayKey) -> None:
        for value in (
            key.execution_id,
            key.run_id,
            key.provider,
            key.request_id,
            key.nonce,
            key.request_sha256,
            key.response_sha256,
        ):
            if not isinstance(value, str) or not value or len(value) > 200:
                raise ValueError("Replay key contains an invalid string")
        if type(key.attempt) is not int or key.attempt < 0:
            raise ValueError("Replay attempt must be a nonnegative integer")
        expected_row = (
            key.execution_id,
            key.run_id,
            key.attempt,
            key.provider,
            key.request_id,
            key.nonce,
            key.request_sha256,
            key.response_sha256,
        )
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            self._validate(db)
            cursor = db.execute(INSERT_SQL, expected_row)
            if cursor.rowcount != 1:
                raise ReplayRejected("Replay claim inserted zero or multiple rows")
            rows = db.execute(SELECT_SQL, (key.request_id, key.nonce)).fetchall()
            if len(rows) != 1 or tuple(rows[0]) != expected_row:
                raise ReplayRejected("Replay claim read-back integrity failure")
            db.commit()
        except sqlite3.IntegrityError as exc:
            db.rollback()
            raise ReplayRejected("Provider evidence replay rejected") from exc
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
