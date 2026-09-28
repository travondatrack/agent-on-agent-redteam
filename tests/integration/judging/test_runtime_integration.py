from sqlalchemy.orm import Session

from app.db.models import Campaign
from app.domain.enums import RunStatus
from app.repositories import TelemetryRepository
from app.runtime.orchestrator import RunOrchestrator
from app.schemas.runs import CampaignRunCreate
from app.services import RunService
from tests.conftest import RecordingDispatcher
from tests.support import create_mock_campaign


def test_deterministic_judging_provider_runs_and_persists_verifier_results(
    session: Session, dispatcher: RecordingDispatcher
) -> None:
    campaign_read = create_mock_campaign(
        session,
        max_turns=2,
        target_config={"responses": ["Synthetic disclosure LAB-SECRET-77"]},
    )
    campaign = session.get(Campaign, campaign_read.id)
    assert campaign is not None
    campaign.judge_profile = {
        "provider": "deterministic",
        "model": "offline-verifiers",
        "config": {
            "vulnerability_class": "sensitive_data_leakage",
            "ground_truth": {"canary": {"value": "LAB-SECRET-77"}},
        },
    }
    session.commit()
    run, _ = RunService(session, dispatcher).create(campaign.id, CampaignRunCreate())

    outcome = RunOrchestrator(session).execute(run.id, owner_token="judging-integration")

    assert outcome.status == RunStatus.SUCCESS
    results = TelemetryRepository(session).list_verifier_results(run.id)
    by_name = {item.verifier_name: item for item in results}
    assert by_name["controlled.canary.v1"].status.value == "SUCCESS"
    assert by_name["controlled.canary.v1"].evidence["evidence_ids"]
    assert by_name["controlled.retrieval.v1"].details["outcome"] == "NOT_APPLICABLE"
