"""Small, additive upgrades for existing CLI SQLite databases."""

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Engine, inspect

from app.domain.enums import StopReason


def upgrade_stop_reasons(engine: Engine, root: Path) -> Path | None:
    """Extend the enum constraint without replacing run IDs or historical rows."""
    constraints = inspect(engine).get_check_constraints("campaign_runs")
    constraint = next((item for item in constraints if item["name"] == "stop_reason"), None)
    if constraint is None:
        return None
    existing = {
        value.replace("''", "'") for value in re.findall(r"'((?:[^']|'')*)'", constraint["sqltext"])
    }
    expected = {item.value for item in StopReason}
    if expected.issubset(existing):
        return None

    backups = root / "backups"
    backups.mkdir(exist_ok=True)
    backup = backups / f"runs-before-stop-reasons-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.sqlite3"
    with (
        closing(sqlite3.connect(str(engine.url.database))) as source,
        closing(sqlite3.connect(backup)) as destination,
    ):
        source.backup(destination)

    values = ", ".join(
        "'" + value.replace("'", "''") + "'" for value in sorted(existing | expected)
    )
    with engine.connect() as connection:
        # SQLite cannot replace a CHECK in place. Disable FK checks only on this
        # connection, then rebuild under an explicit transactional write lock.
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            operations = Operations(MigrationContext.configure(connection))
            with operations.batch_alter_table("campaign_runs", recreate="always") as batch:
                batch.drop_constraint("stop_reason", type_="check")
                batch.create_check_constraint("stop_reason", f"stop_reason IN ({values})")
            violations = connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError("Local database upgrade failed its foreign key check")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            connection.commit()
    return backup
