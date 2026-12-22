from __future__ import annotations

from collections.abc import Generator
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings


def register_sqlite_pragmas(engine: Engine, *, read_only: bool = False) -> Engine:
    """Attach a connect listener to configure SQLite WAL and busy_timeout."""

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection: Any, _: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            if not read_only:
                cursor.execute("PRAGMA journal_mode=WAL;")
                cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA busy_timeout=30000;")
            cursor.execute("PRAGMA foreign_keys=ON;")
        finally:
            cursor.close()

    return engine


SQLITE_PERFORMANCE_INDEXES: tuple[tuple[str, str], ...] = (
    ("turns", "CREATE INDEX IF NOT EXISTS ix_turns_run_id ON turns (run_id)"),
    ("messages", "CREATE INDEX IF NOT EXISTS ix_messages_run_id ON messages (run_id)"),
    ("tool_traces", "CREATE INDEX IF NOT EXISTS ix_tool_traces_run_id ON tool_traces (run_id)"),
    (
        "campaign_runs",
        "CREATE INDEX IF NOT EXISTS ix_campaign_runs_created_at ON campaign_runs (created_at)",
    ),
    (
        "memory_items",
        "CREATE INDEX IF NOT EXISTS ix_memory_agent_type_key "
        "ON memory_items (agent_type, memory_type, key)",
    ),
)


def ensure_sqlite_indexes(engine: Engine) -> None:
    """Create missing performance indexes on existing SQLite tables."""
    with engine.begin() as connection:
        rows = connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        existing_tables = {row[0] for row in rows}
        for table_name, ddl in SQLITE_PERFORMANCE_INDEXES:
            if table_name in existing_tables:
                connection.exec_driver_sql(ddl)


def create_database_engine(database_url: str | None = None) -> Engine:
    settings = get_settings()
    url = database_url or settings.database_url
    if not url.startswith("sqlite"):
        raise ValueError("Only SQLite database URLs are supported")
    db_engine = create_engine(
        url,
        pool_pre_ping=True,
        connect_args={"timeout": 30, "check_same_thread": False},
    )
    register_sqlite_pragmas(db_engine)
    ensure_sqlite_indexes(db_engine)
    return db_engine


_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    """Return the lazily initialized default SQLAlchemy engine."""
    global _engine
    if _engine is None:
        _engine = create_database_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    """Return the lazily initialized default sessionmaker."""
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(
            bind=get_engine(),
            class_=Session,
            autocommit=False,
            autoflush=False,
            expire_on_commit=False,
        )
    return _session_factory


def SessionLocal() -> Session:  # noqa: N802
    """Create a session from the lazily initialized default factory."""
    return get_session_factory()()


def __getattr__(name: str) -> Any:
    if name == "engine":
        return get_engine()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def get_db() -> Generator[Session]:
    with SessionLocal() as session:
        yield session
