from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_dispatcher
from app.db.base import Base
from app.db.models import Campaign  # noqa: F401
from app.db.session import get_db
from app.main import app as application


class RecordingDispatcher:
    def __init__(self) -> None:
        self.run_ids: list[str] = []

    def enqueue(self, run_id: object) -> str:
        value = str(run_id)
        self.run_ids.append(value)
        return f"task-{value}"


@pytest.fixture
def engine() -> Generator[Engine]:
    database_engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(database_engine, "connect")
    def enable_foreign_keys(connection: object, _: object) -> None:
        cursor = connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(database_engine)
    try:
        yield database_engine
    finally:
        with database_engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            Base.metadata.drop_all(connection)
        database_engine.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def session(session_factory: sessionmaker[Session]) -> Generator[Session]:
    with session_factory() as database_session:
        yield database_session


@pytest.fixture
def dispatcher() -> RecordingDispatcher:
    return RecordingDispatcher()


@pytest.fixture
def client(
    session_factory: sessionmaker[Session], dispatcher: RecordingDispatcher
) -> Generator[TestClient]:
    def override_database() -> Generator[Session]:
        with session_factory() as database_session:
            yield database_session

    application.dependency_overrides[get_db] = override_database
    application.dependency_overrides[get_dispatcher] = lambda: dispatcher
    with TestClient(application, raise_server_exceptions=False) as test_client:
        yield test_client
    application.dependency_overrides.clear()


@pytest.fixture
def connection(engine: Engine) -> Connection:
    return engine.connect()
