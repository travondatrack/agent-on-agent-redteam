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
    ("judgements", "CREATE INDEX IF NOT EXISTS ix_judgements_run_id ON judgements (run_id)"),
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
    options: dict[str, object] = {"pool_pre_ping": True}
    is_sqlite = url.startswith("sqlite")
    if is_sqlite:
        options["connect_args"] = {"timeout": 30, "check_same_thread": False}
    else:
        options.update(
            pool_size=settings.database_pool_size,
            max_overflow=settings.database_max_overflow,
            pool_recycle=1800,
        )
    db_engine = create_engine(url, **options)
    if is_sqlite:
        register_sqlite_pragmas(db_engine)
        ensure_sqlite_indexes(db_engine)
    return db_engine


engine = create_database_engine()
SessionLocal = sessionmaker(
    bind=engine,
    class_=Session,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)


def get_db() -> Generator[Session]:
    with SessionLocal() as session:
        yield session
