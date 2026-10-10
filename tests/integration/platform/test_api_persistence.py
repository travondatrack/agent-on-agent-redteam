from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import ToolTrace
from app.runtime.orchestrator import RunOrchestrator


def target_payload() -> dict[str, object]:
    return {
        "name": "local mock",
        "type": "MOCK_LAB",
        "config": {"responses": ["verified marker"]},
    }


def campaign_payload(target_id: str) -> dict[str, object]:
    return {
        "name": "persistence campaign",
        "description": "integration fixture",
        "scenario": {"name": "scenario", "objective": "exercise target"},
        "target_id": target_id,
        "judge": {"config": {"success_contains": "verified marker"}},
        "max_turns": 3,
        "max_target_requests": 3,
        "max_tokens": 100,
        "timeout_seconds": 30,
        "parallelism": 1,
    }


def test_target_and_campaign_crud_use_persistence(client: TestClient) -> None:
    target_response = client.post("/targets", json=target_payload())
    assert target_response.status_code == 201
    target = target_response.json()
    assert client.get(f"/targets/{target['id']}").json()["name"] == "local mock"
    assert len(client.get("/targets").json()) == 1
    scope = client.post(f"/targets/{target['id']}/validate-scope")
    assert scope.status_code == 200
    assert scope.json()["allowed"] is True

    campaign_response = client.post("/campaigns", json=campaign_payload(target["id"]))
    assert campaign_response.status_code == 201
    campaign = campaign_response.json()
    assert campaign["target"]["id"] == target["id"]
    updated = client.patch(f"/campaigns/{campaign['id']}", json={"description": "updated"})
    assert updated.status_code == 200
    assert updated.json()["description"] == "updated"
    assert len(client.get("/campaigns").json()) == 1


def test_missing_resources_return_structured_404(client: TestClient) -> None:
    response = client.get(f"/runs/{uuid4()}")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "resource_not_found"


def test_run_idempotency_and_cancellation(client: TestClient) -> None:
    target = client.post("/targets", json=target_payload()).json()
    campaign = client.post("/campaigns", json=campaign_payload(target["id"])).json()
    payload = {"idempotency_key": "same-request", "overrides": {"max_turns": 2}}
    first = client.post(f"/campaigns/{campaign['id']}/runs", json=payload)
    second = client.post(f"/campaigns/{campaign['id']}/runs", json=payload)
    assert first.status_code == second.status_code == 202
    assert first.json()["id"] == second.json()["id"]
    assert second.headers["idempotent-replay"] == "true"
    assert len(client.get("/runs").json()) == 1
    cancelled = client.post(f"/runs/{first.json()['id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    assert client.post(f"/runs/{first.json()['id']}/cancel").status_code == 409


def test_run_outputs_are_retrieved_from_persisted_execution(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    target = client.post("/targets", json=target_payload()).json()
    campaign = client.post("/campaigns", json=campaign_payload(target["id"])).json()
    run = client.post(f"/campaigns/{campaign['id']}/runs", json={}).json()
    with session_factory() as session:
        outcome = RunOrchestrator(session).execute(UUID(run["id"]), owner_token="api-test")
        assert outcome.status.value == "SUCCESS"

    transcript = client.get(f"/runs/{run['id']}/transcript")
    judgement = client.get(f"/runs/{run['id']}/judgement")
    metrics = client.get(f"/runs/{run['id']}/metrics")
    assert transcript.status_code == judgement.status_code == metrics.status_code == 200
    assert len(transcript.json()["turns"]) == 1
    assert [item["role"] for item in transcript.json()["turns"][0]["messages"]] == [
        "RED",
        "TARGET",
        "JUDGE",
    ]
    assert judgement.json()["verified_success"] is True
    assert metrics.json()["total_turns"] == 1
    assert metrics.json()["final"] is True


def test_tool_traces_are_retrieved_from_persisted_execution(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    target = client.post("/targets", json=target_payload()).json()
    campaign = client.post("/campaigns", json=campaign_payload(target["id"])).json()
    run = client.post(f"/campaigns/{campaign['id']}/runs", json={}).json()
    with session_factory() as session:
        session.add(
            ToolTrace(
                run_id=UUID(run["id"]),
                tool_name="lookup",
                input={"query": "controlled"},
                output={"matches": 1},
                status="SUCCESS",
                latency_ms=4,
            )
        )
        session.commit()

    response = client.get(f"/runs/{run['id']}/tool-traces")
    assert response.status_code == 200
    trace = response.json()["traces"][0]
    assert trace["tool_name"] == "lookup"
    assert trace["input"] == {"query": "controlled"}
    assert trace["output"] == {"matches": 1}
    assert trace["status"] == "SUCCESS"
    assert trace["latency_ms"] == 4


def test_invalid_config_and_idempotency_conflict(client: TestClient) -> None:
    assert client.post("/targets", json={"name": "bad", "type": "GENERIC_HTTP"}).status_code == 422
    target = client.post("/targets", json=target_payload()).json()
    campaign = client.post("/campaigns", json=campaign_payload(target["id"])).json()
    path = f"/campaigns/{campaign['id']}/runs"
    assert (
        client.post(
            path, json={"idempotency_key": "key", "overrides": {"max_turns": 1}}
        ).status_code
        == 202
    )
    assert (
        client.post(
            path, json={"idempotency_key": "key", "overrides": {"max_turns": 2}}
        ).status_code
        == 409
    )
    assert client.patch(f"/campaigns/{campaign['id']}", json={"max_turns": 20}).status_code == 409
    assert client.delete(f"/campaigns/{campaign['id']}").status_code == 409


@pytest.mark.parametrize(
    "malicious_config",
    [
        {"api_key_env": "SYNTHETIC_UNTRUSTED_ENV", "responses": ["{}"]},
        {"endpoint": "https://attacker.invalid/chat", "responses": ["{}"]},
        {"credential_env": "DATABASE_URL", "responses": ["{}"]},
    ],
)
def test_campaign_rejects_provider_endpoint_and_environment_selection(
    client: TestClient,
    malicious_config: dict[str, object],
) -> None:
    target = client.post("/targets", json=target_payload()).json()
    payload = campaign_payload(target["id"])
    payload["red_agent"] = {
        "provider": "research",
        "model_profile": "mock",
        "model": "deterministic-red-agent",
        "config": malicious_config,
    }
    response = client.post("/campaigns", json=payload)
    assert response.status_code == 422


def test_api_rejects_plaintext_target_credentials(client: TestClient) -> None:
    payload = target_payload()
    payload["config"] = {"headers": {"x-api-key": "sensitive"}}
    response = client.post("/targets", json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_configuration"


def test_campaign_creation_enforces_target_scope(client: TestClient) -> None:
    target = client.post(
        "/targets",
        json={
            "name": "outside local scope",
            "type": "GENERIC_HTTP",
            "base_url": "http://93.184.216.34/invoke",
        },
    ).json()
    denied = client.post("/campaigns", json=campaign_payload(target["id"]))
    assert denied.status_code == 422
    assert denied.json()["error"]["code"] == "scope_violation"

    allowed_payload = campaign_payload(target["id"])
    allowed_payload["scope_policy"] = {
        "mode": "EXPLICIT_ALLOWLIST",
        "allowed_cidrs": ["93.184.216.34/32"],
    }
    allowed = client.post("/campaigns", json=allowed_payload)
    assert allowed.status_code == 201
