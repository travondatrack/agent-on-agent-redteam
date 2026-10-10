from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.dependencies import get_target_service
from app.core.config import Settings
from app.main import create_app


class EmptyTargetService:
    def list(self, *, include_disabled: bool = False) -> list[object]:
        _ = include_disabled
        return []


def test_local_mode_keeps_developer_api_available() -> None:
    client = TestClient(create_app(Settings(_env_file=None, app_env="local")))
    assert client.get("/openapi.json").status_code == 200


def test_staging_requires_backend_bearer_auth_except_health() -> None:
    settings = Settings(
        _env_file=None,
        app_env="staging",
        api_auth_token=SecretStr("synthetic-api-auth-token"),
    )
    application = create_app(settings)
    application.dependency_overrides[get_target_service] = lambda: EmptyTargetService()
    client = TestClient(application)
    assert client.get("/health").status_code == 200
    denied = client.get("/targets")
    assert denied.status_code == 401
    allowed = client.get(
        "/targets",
        headers={"Authorization": "Bearer synthetic-api-auth-token"},
    )
    assert allowed.status_code == 200
