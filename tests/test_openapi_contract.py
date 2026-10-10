import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app


def test_openapi_contains_core_paths() -> None:
    client = TestClient(app)

    response = client.get("/openapi.json")

    assert response.status_code == 200
    paths = response.json()["paths"]
    assert "/health" in paths
    assert "/campaigns" in paths
    assert "/campaigns/{campaign_id}/runs" in paths
    assert "/runs/{run_id}/cancel" in paths
    assert "/runs/{run_id}/tool-traces" in paths
    assert "/targets/{target_id}/validate-scope" in paths
    assert "HTTPBearer" in response.json()["components"]["securitySchemes"]
    assert paths["/campaigns"]["post"]["security"] == [{"HTTPBearer": []}]
    assert "security" not in paths["/health"]["get"]
    assert "HTTPBearer" in response.json()["components"]["securitySchemes"]
    assert paths["/campaigns"]["post"]["security"] == [{"HTTPBearer": []}]
    assert "security" not in paths["/health"]["get"]


def test_exported_openapi_matches_application() -> None:
    exported = json.loads(Path("contracts/openapi.json").read_text(encoding="utf-8"))
    assert exported == app.openapi()
