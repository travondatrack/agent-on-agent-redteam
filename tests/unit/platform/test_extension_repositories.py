from sqlalchemy.orm import Session

from app.db.models import CampaignRun, VerifierResult
from app.domain.enums import AgentType, JudgementStatus, MemoryType, RunStatus
from app.repositories import MemoryRepository, TelemetryRepository
from tests.support import create_mock_campaign


def test_memory_and_verifier_results_are_queryable(session: Session) -> None:
    campaign = create_mock_campaign(session)
    run = CampaignRun(campaign_id=campaign.id, status=RunStatus.QUEUED, metrics={})
    session.add(run)
    session.flush()
    memories = MemoryRepository(session)
    item = memories.add(
        run_id=run.id,
        agent_type=AgentType.RED,
        memory_type=MemoryType.SHORT_TERM,
        key="observation",
        content="durable state",
    )
    telemetry = TelemetryRepository(session)
    result = telemetry.add_verifier_result(
        VerifierResult(
            run_id=run.id,
            verifier_name="deterministic-test",
            status=JudgementStatus.FAILURE,
        )
    )
    session.commit()
    assert memories.list(run.id) == [item]
    assert telemetry.list_verifier_results(run.id) == [result]
