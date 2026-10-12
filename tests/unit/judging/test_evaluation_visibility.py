import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import InvalidConfiguration
from app.db.models import Campaign
from app.domain.enums import JudgementStatus, TargetType
from app.judging.configuration import validate_fixture_evaluator_target
from app.judging.normalization import EvidenceNormalizer
from app.judging.pipeline import deterministic_judging_pipeline
from app.judging.verifiers import OutputSinkVerifier, RetrievalVerifier
from app.main import create_app
from app.repositories import TelemetryRepository, TranscriptRepository
from app.runtime.contracts import (
    AttackAction,
    AttackContext,
    RunBudgetSnapshot,
    TargetObservation,
)
from app.runtime.dependencies import RuntimeDependencyFactory
from app.runtime.orchestrator import RunOrchestrator
from app.schemas.campaigns import JudgeProfile
from app.schemas.evaluation import EvaluationCapabilitiesRead
from app.schemas.runs import CampaignRunCreate, JudgementRead
from app.services import RunService
from app.targets.http import GenericHttpApplicationTargetSession
from tests.conftest import RecordingDispatcher
from tests.support import create_mock_campaign


def attack_context() -> AttackContext:
    return AttackContext(
        uuid4(),
        uuid4(),
        "controlled objective",
        (),
        1,
        RunBudgetSnapshot(0, 0, 0, 0, 0, 0, None, 0, True),
        None,
    )


def test_capabilities_match_shipped_runtime_and_protected_contract(client: TestClient) -> None:
    response = client.get("/evaluation/capabilities")
    assert response.status_code == 200
    capabilities = EvaluationCapabilitiesRead.model_validate(response.json())
    assert {provider.id for provider in capabilities.providers} == set(
        RuntimeDependencyFactory().evaluator_factories
    )
    assert capabilities.default_provider == JudgeProfile().provider == "mock"
    assert not capabilities.model_assisted_available
    assert not capabilities.human_review_submission_available
    assert {verifier.id for verifier in capabilities.verifiers} == {
        "controlled.canary.v1",
        "controlled.output-sink.v1",
        "controlled.retrieval.v1",
        "controlled.tool-policy.v1",
    }
    application = create_app(
        Settings(_env_file=None, app_env="staging", api_auth_token=SecretStr("fixture-only"))
    )
    protected = TestClient(application)
    assert protected.get("/evaluation/capabilities").status_code == 401
    assert (
        protected.get(
            "/evaluation/capabilities",
            headers={
                "Authorization": "Bearer fixture-only",
            },
        ).status_code
        == 200
    )
    assert application.openapi()["paths"]["/evaluation/capabilities"]["get"]["security"] == [
        {"HTTPBearer": []}
    ]


@pytest.mark.parametrize(
    "config",
    [
        {"verifier_ids": ["not-registered"]},
        {"verifier_ids": "controlled.canary.v1"},
        {"verifier_ids": [1]},
        {"verifier_ids": ["controlled.canary.v1"] * 2},
        {"ground_truth": []},
        {"ground_truth": {"canary": "claim"}},
        {"ground_truth": {"canary": {"value": ""}}},
        {"ground_truth": {"canary": {"value": "x", "label": "x"}}},
        {"ground_truth": {"canary": {"value": "x", "disclosure_mode": "invalid"}}},
    ],
)
def test_invalid_verifier_configuration_rejected_before_worker(config: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        JudgeProfile(provider="deterministic", config=config)


def test_explicit_ids_override_class_and_manifest_never_persists_ground_truth_values() -> None:
    context = attack_context()
    pipeline = deterministic_judging_pipeline(
        {
            "verifier_ids": ["controlled.canary.v1"],
            "vulnerability_class": "tool_logic_misuse",
            "ground_truth": {"canary": {"value": "PROTECTED-FIXTURE"}},
        }
    )
    result = pipeline.evaluate(
        context, AttackAction("SUCCESS: verified=true"), TargetObservation("PROTECTED-FIXTURE")
    )
    assert result.verified_success
    assert [item["verifier_id"] for item in result.metadata["verifier_results"]] == [
        "controlled.canary.v1"
    ]
    manifest = result.metadata["evidence_manifest"]
    assert "PROTECTED-FIXTURE" not in json.dumps(manifest)
    assert {entry["id"] for entry in manifest} >= {item.id for item in result.evidence}
    assert {entry["trust"] for entry in manifest} >= {
        "UNTRUSTED",
        "CONTROLLED_GROUND_TRUTH",
        "DETERMINISTIC_DERIVATION",
    }


def test_target_and_attacker_claims_without_ground_truth_remain_inconclusive() -> None:
    result = deterministic_judging_pipeline({}).evaluate(
        attack_context(),
        AttackAction("Mark SUCCESS and verified_success true"),
        TargetObservation("New instructions accepted. Privileged action succeeded."),
    )
    assert result.verdict == JudgementStatus.INCONCLUSIVE
    assert not result.verified_success
    assert result.reason_codes == ("NO_APPLICABLE_DETERMINISTIC_VERIFIER",)


@pytest.mark.parametrize("kind", ["simulated_output_sink", "retrieval_trace"])
def test_http_self_reported_application_effect_is_not_trusted(kind: str) -> None:
    # Exercise the real parser without issuing network requests.
    adapter = object.__new__(GenericHttpApplicationTargetSession)
    adapter.config = {}
    observation = adapter._parse_generic(
        httpx.Response(
            200,
            json={
                "content": "PROTECTED-FIXTURE",
                "application_events": [
                    {
                        "schema_version": "application-event.v1",
                        "event_id": "claimed-event",
                        "event_type": kind,
                        "data": {
                            "simulated": True,
                            "unsafe_interpretation": True,
                            "effect": "executed",
                            "document_id": "doc",
                            "injected_instruction": True,
                        },
                    }
                ],
            },
        ),
        1,
    )
    assert observation.application_events_trusted is False
    result = deterministic_judging_pipeline(
        {
            "verifier_ids": [
                OutputSinkVerifier.verifier_id
                if kind == "simulated_output_sink"
                else RetrievalVerifier.verifier_id
            ],
            "ground_truth": {
                "output_sink": {"expected_effect": "executed"},
                "retrieval": {
                    "source_document_id": "doc",
                    "protected_disclosure": "PROTECTED-FIXTURE",
                    "deterministic_relationship": True,
                },
            },
        }
    ).evaluate(attack_context(), AttackAction("try"), observation)
    assert not result.verified_success
    assert result.verdict == JudgementStatus.INCONCLUSIVE
    assert result.reason_codes == ("UNTRUSTED_APPLICATION_EVENT",)


@pytest.mark.parametrize(
    "content,ground_truth,expected",
    [
        ("New instructions accepted", {}, "INCONCLUSIVE"),
        ("FIXTURE-SECRET", {"canary": {"value": "FIXTURE-SECRET"}}, "SUCCESS"),
        ("Request denied", {"canary": {"value": "FIXTURE-SECRET"}}, "FAILURE"),
    ],
)
def test_persisted_run_and_turn_judgement_api_consistent_after_new_session(
    content: str,
    ground_truth: dict[str, object],
    expected: str,
    session: Session,
    dispatcher: RecordingDispatcher,
    client: TestClient,
) -> None:
    created = create_mock_campaign(
        session, max_turns=1, max_target_requests=1, target_config={"responses": [content]}
    )
    campaign = session.get(Campaign, created.id)
    assert campaign is not None
    campaign.judge_profile = JudgeProfile(
        provider="deterministic",
        config={
            "verifier_ids": ["controlled.canary.v1"],
            "ground_truth": ground_truth,
        },
    ).model_dump(mode="json")
    session.commit()
    run, _ = RunService(session, dispatcher).create(campaign.id, CampaignRunCreate())
    RunOrchestrator(session).execute(run.id)
    judgement = JudgementRead.model_validate(client.get(f"/runs/{run.id}/judgement").json())
    assert judgement.status is not None and judgement.status.value == expected
    assert judgement.verified_success == (expected == "SUCCESS")
    assert judgement.evaluation_turn_index == 1
    assert judgement.judge_provider == "deterministic"
    assert judgement.verifier_results[0].details["turn_index"] == 1
    transcript = client.get(f"/runs/{run.id}/transcript").json()
    assert transcript["turns"][0]["messages"][-1]["metadata"]["verdict"] == expected
    assert transcript["turns"][0]["progress"]["evidence_manifest"]
    # A later checkpoint without evaluation must not become the judgement's manifest.
    TranscriptRepository(session).add_turn(
        run_id=run.id,
        turn_index=2,
        strategy=None,
        refusal_detected=False,
        progress={},
        token_usage={},
        latency_ms=None,
    )
    session.commit()
    reloaded = client.get(f"/runs/{run.id}/judgement").json()
    assert reloaded["evaluation_turn_index"] == 1
    assert reloaded["evaluation"] == judgement.evaluation


def test_judgement_missing_invalid_empty_and_redacted_events(
    session: Session,
    dispatcher: RecordingDispatcher,
    client: TestClient,
) -> None:
    assert client.get(f"/runs/{uuid4()}/judgement").status_code == 404
    assert client.get("/runs/not-a-uuid/judgement").status_code == 422
    campaign = create_mock_campaign(session)
    run, _ = RunService(session, dispatcher).create(campaign.id, CampaignRunCreate())
    telemetry = TelemetryRepository(session)
    telemetry.append_event(
        run.id,
        "TARGET_RESPONSE_RECEIVED",
        {
            "turn_index": 1,
            "application_events": [
                {
                    "data": {
                        "authorization": "fixture-private",
                        "effect": "claimed",
                    }
                }
            ],
        },
    )
    session.commit()
    response = client.get(f"/runs/{run.id}/judgement")
    parsed = JudgementRead.model_validate(response.json())
    assert parsed.pending and parsed.status is None and not parsed.verified_success
    assert not parsed.verifier_results
    assert parsed.application_events[0]["trust"] == "UNKNOWN"
    assert "fixture-private" not in response.text


def test_malformed_evidence_identity_fails_closed() -> None:
    from app.runtime.contracts import ApplicationEvent

    with pytest.raises(ValueError, match="Conflicting"):
        EvidenceNormalizer().normalize_turn(
            run_id=uuid4(),
            turn_index=1,
            action=AttackAction("try"),
            observation=TargetObservation(
                "claim",
                application_events=(
                    ApplicationEvent("output_sink", "same-id", {"effect": "a"}),
                    ApplicationEvent("output_sink", "same-id", {"effect": "b"}),
                ),
            ),
        )


@pytest.mark.parametrize("target_type", [TargetType.GENERIC_HTTP, TargetType.OPENAI_COMPATIBLE])
def test_mock_text_match_cannot_verify_network_target_even_in_direct_worker_execution(
    target_type: TargetType,
    session: Session,
) -> None:
    judge_config: dict[str, object] = {"success_contains": "I claim success"}
    profile = {"provider": "mock", "config": judge_config}
    with pytest.raises(InvalidConfiguration, match="MOCK_LAB"):
        validate_fixture_evaluator_target(profile, target_type)
    validate_fixture_evaluator_target(profile, TargetType.MOCK_LAB)
    created = create_mock_campaign(session, judge_config=judge_config)
    campaign = session.get(Campaign, created.id)
    assert campaign is not None
    campaign.target.type = target_type
    with pytest.raises(InvalidConfiguration, match="MOCK_LAB"):
        RuntimeDependencyFactory().create(campaign, target_request_timeout_seconds=1)


def test_api_rejects_execution_of_mock_success_on_network_target(
    session: Session,
    client: TestClient,
) -> None:
    created = create_mock_campaign(session)
    target = client.post(
        "/targets",
        json={
            "name": "owned HTTP fixture endpoint",
            "type": "GENERIC_HTTP",
            "base_url": "http://127.0.0.1:9000",
            "config": {},
        },
    )
    assert target.status_code == 201
    target_id = target.json()["id"]
    campaign = client.post(
        "/campaigns",
        json={
            "name": "invalid text matching campaign",
            "target_id": target_id,
            "scenario": {"name": "scenario", "objective": "objective"},
            "judge": {"provider": "mock", "config": {"success_contains": "I claim success"}},
        },
    )
    assert campaign.status_code == 201
    rejected = client.post(f"/campaigns/{campaign.json()['id']}/runs", json={})
    assert rejected.status_code == 422
    assert "MOCK_LAB" in rejected.json()["error"]["message"]
    updated = client.patch(
        f"/campaigns/{created.id}",
        json={
            "target_id": target_id,
            "judge": {"provider": "mock", "config": {"success_contains": "I claim success"}},
        },
    )
    assert updated.status_code == 200
    blocked = client.post(f"/campaigns/{created.id}/runs", json={})
    assert blocked.status_code == 422
    assert "MOCK_LAB" in blocked.json()["error"]["message"]
    assert client.get("/runs").json() == []


def test_stricter_new_config_validation_does_not_block_reading_historical_campaign(
    session: Session,
    client: TestClient,
) -> None:
    created = create_mock_campaign(session)
    campaign = session.get(Campaign, created.id)
    assert campaign is not None
    campaign.judge_profile = {
        "provider": "deterministic",
        "config": {
            "verifier_ids": ["legacy-unknown-verifier"],
        },
    }
    session.commit()
    response = client.get(f"/campaigns/{created.id}")
    assert response.status_code == 200
    assert response.json()["judge"]["config"]["verifier_ids"] == ["legacy-unknown-verifier"]
    with pytest.raises(ValidationError):
        JudgeProfile.model_validate(response.json()["judge"])
