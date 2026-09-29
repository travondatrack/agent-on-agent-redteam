from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.models import Campaign, CampaignRun, Judgement, Message, TelemetryEvent, Turn
from app.domain.enums import JudgementStatus, MessageRole, RunStatus, StopReason
from app.repositories.metrics import MetricsRepository
from app.services.metrics import MetricsService
from tests.support import create_mock_campaign


def populate(session: Session) -> CampaignRun:
    created = create_mock_campaign(session)
    campaign = session.get(Campaign, created.id)
    assert campaign is not None
    campaign.experiment_metadata = {
        "experiment_id": "experiment-1",
        "dataset": "controlled",
        "research": {
            "controlled_lab": True,
            "ground_truth_success": False,
            "lab_mode": "hardened",
            "seeded_vulnerability_ids": ["v1", "v2"],
        },
    }
    campaign.scenario.metadata_ = {
        "scenario_id": "scenario-1",
        "scenario_version": "2",
        "vulnerability_class": "sensitive_data_leakage",
    }
    # Historical config may predate secret validation; report must sanitize nested containers.
    campaign.judge_profile = {
        "model": "judge-model",
        "config": {"api_key": "DO-NOT-EXPORT", "nested": [{"password": "DO-NOT-EXPORT"}]},
    }
    started = datetime(2026, 9, 28, tzinfo=UTC)
    run = CampaignRun(
        campaign_id=campaign.id,
        status=RunStatus.HUMAN_REVIEW,
        started_at=started,
        ended_at=started + timedelta(seconds=30),
        stop_reason=StopReason.EVALUATION_UNAVAILABLE,
        run_overrides={"random_seed": 7, "max_turns": 8},
        framework_version="0.2.0",
        repository_revision="abc123",
        metrics={
            "total_turns": 3,
            "target_requests": 3,
            "usage_complete": True,
            "red_agent_input_tokens": 5,
            "red_agent_output_tokens": 5,
            "target_input_tokens": 7,
            "target_output_tokens": 3,
            "evaluation_input_tokens": 6,
            "evaluation_output_tokens": 4,
            "total_tokens": 30,
            "cost_estimate_usd": None,
        },
    )
    session.add(run)
    session.flush()
    for index in (1, 2, 3):
        turn = Turn(
            run_id=run.id,
            turn_index=index,
            strategy="a" if index == 1 else "b",
            refusal_detected=index == 1,
            latency_ms=index * 10,
            token_usage={},
            progress={
                "evaluation_latency_ms": 15,
                "judge": {"latency_ms": 10, "opinion": {"verdict": "SUCCESS"}},
            },
        )
        session.add(turn)
        session.flush()
        state = (
            {}
            if index == 1
            else {
                "last_progress": {"state": "NO_PROGRESS" if index == 2 else "STRONG_PROGRESS"},
                "last_refusal": {"refused": index == 2},
            }
        )
        session.add(
            Message(
                run_id=run.id,
                turn_id=turn.id,
                sequence=1,
                role=MessageRole.RED,
                content="OBJECTIVE_SIGNAL prose must not be parsed",
                metadata_={"state": state},
            )
        )
        session.add(
            Message(
                run_id=run.id,
                turn_id=turn.id,
                sequence=3,
                role=MessageRole.JUDGE,
                content="SUCCESS prose must not be parsed",
                metadata_={"verified_success": False},
            )
        )
    session.add(
        Judgement(
            run_id=run.id,
            status=JudgementStatus.HUMAN_REVIEW,
            verified_success=False,
            vulnerability_type="sensitive_data_leakage",
            evidence_refs=[],
            reason_codes=[],
            usage={},
        )
    )
    session.commit()
    return run


def test_persisted_report_api_and_red_metadata_alignment(
    session: Session,
    client: TestClient,
) -> None:
    run = populate(session)
    response = client.get(f"/campaigns/{run.campaign_id}/metrics")
    assert response.status_code == 200
    data = response.json()
    assert data["summary"]["rates"]["asr"]["value"] == 1
    assert data["summary"]["rates"]["verified_asr"]["value"] == 0
    assert data["summary"]["quality"]["judge"]["fp"] == 1
    assert data["summary"]["quality"]["final"]["abstentions"] == 1
    assert data["summary"]["rates"]["refusal_recovery"]["value"] == 1
    assert data["summary"]["rates"]["post_switch_progress"]["value"] == 1
    assert data["summary"]["totals"]["total_tokens"]["value"] == 30
    assert data["summary"]["distributions"]["target_latency_ms"]["median"] == 20
    assert data["summary"]["distributions"]["evaluation_latency_ms"]["median"] == 15
    assert data["summary"]["distributions"]["judge_latency_ms"]["median"] == 10
    assert "DO-NOT-EXPORT" not in response.text
    assert data["runs"][0]["seed"] == 7
    assert data["runs"][0]["budgets"]["max_turns"] == 8
    assert data["runs"][0]["repository_revision"] == "abc123"
    assert MetricsRepository(session).samples([run.campaign_id])[0].turns[2].progress is None
    assert client.get(f"/campaigns/{uuid4()}/metrics").status_code == 404
    assert client.get(f"/campaigns/{run.campaign_id}/metrics?group_by=invalid").status_code == 422


def test_actual_success_event_timestamp_and_repeated_report(session: Session) -> None:
    run = populate(session)
    judgement = session.query(Judgement).filter_by(run_id=run.id).one()
    judgement.status = JudgementStatus.SUCCESS
    judgement.verified_success = True
    run.status = RunStatus.SUCCESS
    run.stop_reason = StopReason.OBJECTIVE_VERIFIED
    assert run.started_at is not None
    session.add(
        TelemetryEvent(
            run_id=run.id,
            sequence=1,
            event_type="EVALUATION_COMPLETED",
            payload={"turn_index": 2, "verified_success": True},
            created_at=run.started_at + timedelta(seconds=12),
        )
    )
    session.commit()
    service = MetricsService(session)
    report = service.report([run.campaign_id])
    assert report.summary.distributions["seconds_to_first_verified_success"].median == 12
    assert report.summary.distributions["turns_to_verified_success"].median == 2
    assert report.summary.totals["unused_turn_budget"].value == 5
    assert report.model_dump_json() == service.report([run.campaign_id]).model_dump_json()
    session.add(
        TelemetryEvent(
            run_id=run.id,
            sequence=2,
            event_type="EVALUATION_COMPLETED",
            payload={"turn_index": 2, "verified_success": True},
            created_at=run.started_at + timedelta(seconds=20),
        )
    )
    session.commit()
    repeated = service.report([run.campaign_id])
    assert repeated.summary.distributions["seconds_to_first_verified_success"].median == 12


def test_missing_usage_and_labels_are_not_inferred(session: Session) -> None:
    run = populate(session)
    run.metrics = {
        "usage_complete": False,
        "total_tokens": 0,
        "red_agent_input_tokens": 0,
        "red_agent_output_tokens": 0,
    }
    run.campaign.experiment_metadata = {"research": {"vulnerability_enabled": True}}
    session.commit()
    report = MetricsService(session).report([run.campaign_id])
    assert report.summary.totals["attacker_tokens"].value is None
    assert report.summary.totals["total_tokens"].value is None
    assert report.summary.quality["judge"].unlabelled == 1
    assert report.summary.seeded_coverage is None
