import json
import os
from datetime import UTC, datetime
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
        assert revision == "20261008_0002"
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


def test_migration_normalizes_legacy_red_agent_profile(tmp_path: Path) -> None:
    database = tmp_path / "legacy-profile.db"
    url = f"sqlite+pysqlite:///{database.as_posix()}"
    config = Config("alembic.ini")
    set_alembic_database_url(config, url)
    command.upgrade(config, "20260917_0001")
    engine = sa.create_engine(url)
    identifier = uuid4().hex
    now = datetime.now(UTC).isoformat()
    profile = {
        "provider": "not-registered",
        "model": "deterministic-red-agent",
        "strategy_set": [],
        "memory_enabled": True,
        "generation_parameters": {},
        "config": {"actions": ["controlled"], "model_provider": "legacy"},
    }
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO campaigns ("
                    "id, name, status, scenario_id, red_agent_profile, target_id, "
                    "judge_profile, scope_policy_id, max_turns, max_target_requests, "
                    "max_tokens, timeout_seconds, parallelism, experiment_metadata, "
                    "created_at, updated_at"
                    ") VALUES ("
                    ":id, 'legacy', 'ACTIVE', :scenario_id, :profile, :target_id, "
                    ":judge, :scope_id, 1, 1, 100, 30, 1, '{}', :created_at, :updated_at"
                    ")"
                ),
                {
                    "id": identifier,
                    "scenario_id": uuid4().hex,
                    "profile": json.dumps(profile),
                    "target_id": uuid4().hex,
                    "judge": json.dumps({"provider": "mock", "model": "deterministic-evaluator"}),
                    "scope_id": uuid4().hex,
                    "created_at": now,
                    "updated_at": now,
                },
            )
        command.upgrade(config, "head")
        with engine.connect() as connection:
            stored = connection.scalar(
                sa.text("SELECT red_agent_profile FROM campaigns WHERE id = :id"),
                {"id": identifier},
            )
        assert isinstance(stored, str)
        normalized = json.loads(stored)
        assert normalized["config"] == {"actions": ["controlled"]}
        assert normalized["provider"] == "mock"
        assert normalized["model_profile"] == "mock"
    finally:
        engine.dispose()
