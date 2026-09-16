from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from app.main import app


def test_health() -> None:
    client = TestClient(app)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


class ReadyRedis:
    def ping(self) -> bool:
        return True

    def close(self) -> None:
        return None


def test_readiness_reports_dependency_state(client: TestClient, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.api.routes.health.Redis.from_url", lambda *_args, **_kwargs: ReadyRedis()
    )
    response = client.get("/readiness")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "components": {
            "postgresql": {"ready": True},
            "redis": {"ready": True},
        },
    }
