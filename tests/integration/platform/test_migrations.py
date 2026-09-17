import os
from pathlib import Path
from urllib.parse import quote_plus
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from sqlalchemy.engine import make_url

from alembic import command
from app.db.migrations import set_alembic_database_url

EXPECTED_TABLES = {
    "alembic_version",
    "campaign_runs",
    "campaigns",
    "judgements",
    "memory_items",
    "messages",
    "scenarios",
    "scope_policies",
    "targets",
    "telemetry_events",
    "tool_traces",
    "turns",
    "verifier_results",
}


def migrate(url: str) -> None:
    config = Config("alembic.ini")
    set_alembic_database_url(config, url)
    command.upgrade(config, "head")


def test_alembic_database_url_preserves_percent_encoded_query_parameters() -> None:
    url = (
        "postgresql+psycopg://redteam:redteam@localhost/redteam"
        "?options=-csearch_path%3Dmigration_regression"
    )
    config = Config()

    set_alembic_database_url(config, url)

    assert config.get_main_option("sqlalchemy.url") == url


def test_migration_creates_an_empty_database(tmp_path: Path) -> None:
    database = tmp_path / "migration.db"
    url = f"sqlite+pysqlite:///{database.as_posix()}"
    migrate(url)
    engine = sa.create_engine(url)
    try:
        assert set(sa.inspect(engine).get_table_names()) >= EXPECTED_TABLES
        with engine.connect() as connection:
            revision = connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
        assert revision == "20260917_0001"
    finally:
        engine.dispose()


@pytest.mark.integration
def test_migration_creates_an_isolated_postgresql_schema() -> None:
    database_url = os.getenv("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("TEST_DATABASE_URL is not configured")
    parsed = make_url(database_url)
    if parsed.get_backend_name() != "postgresql":
        pytest.skip("TEST_DATABASE_URL is not PostgreSQL")
    schema = f"migration_{uuid4().hex}"
    admin_engine = sa.create_engine(database_url)
    with admin_engine.begin() as connection:
        connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
    options = quote_plus(f"-csearch_path={schema}")
    separator = "&" if "?" in database_url else "?"
    schema_url = f"{database_url}{separator}options={options}"
    try:
        migrate(schema_url)
        migrated_engine = sa.create_engine(schema_url)
        try:
            assert set(sa.inspect(migrated_engine).get_table_names()) >= EXPECTED_TABLES
        finally:
            migrated_engine.dispose()
    finally:
        with admin_engine.begin() as connection:
            connection.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin_engine.dispose()
