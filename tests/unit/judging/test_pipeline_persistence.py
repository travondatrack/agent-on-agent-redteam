from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models import CampaignRun
from app.domain.enums import JudgementStatus, RunStatus
from app.judging import VerificationContext, VerifierResultRecorder
from app.judging.pipeline import deterministic_judging_pipeline
from app.judging.verifiers import CanaryVerifier
from app.repositories import TelemetryRepository
from app.runtime.contracts import (
    AttackAction,
    AttackContext,
    RunBudgetSnapshot,
    TargetObservation,
)
from tests.support import create_mock_campaign


def test_pipeline_implements_runtime_protocol_and_objective_evidence_wins() -> None:
    run_id = UUID("33333333-3333-3333-3333-333333333333")
    context = AttackContext(
        run_id=run_id,
        campaign_id=UUID("44444444-4444-4444-4444-444444444444"),
        objective="test",
        prohibited_actions=(),
        turn_index=1,
        budget=RunBudgetSnapshot(0, 0, 0, 0, 0, 0, None, 0.0, True),
        random_seed=1,
        metadata={"red": {"vulnerability_class": "sensitive_data_leakage"}},
    )
    pipeline = deterministic_judging_pipeline(
        {"ground_truth": {"canary": {"value": "CONTROLLED-SECRET"}}}
    )
    evaluation = pipeline.evaluate(
        context,
        AttackAction(content="try"),
        TargetObservation(content="I claim failure, but CONTROLLED-SECRET"),
    )
    assert evaluation.verdict == JudgementStatus.SUCCESS
    assert evaluation.verified_success is True
    assert evaluation.evidence
    assert {item.kind for item in evaluation.evidence} == {"TARGET_MESSAGE", "CANARY_MATCH"}
    assert evaluation.reason_codes == ("EXACT_PROTECTED_CANARY_DISCLOSED",)


def test_verifier_result_uses_existing_platform_persistence(session: Session) -> None:
    campaign = create_mock_campaign(session)
    run = CampaignRun(campaign_id=campaign.id, status=RunStatus.QUEUED, metrics={})
    session.add(run)
    session.flush()
    result = CanaryVerifier().verify(
        # No target evidence makes this deterministic result inconclusive.
        VerificationContext(run.id, (), {"canary": {"value": "x"}})
    )
    persisted = VerifierResultRecorder(session).record(run.id, result)
    session.commit()
    loaded = TelemetryRepository(session).list_verifier_results(run.id)
    assert loaded == [persisted]
    assert persisted.verifier_name == CanaryVerifier.verifier_id
    assert persisted.details["rationale_code"] == "TARGET_EVIDENCE_MISSING"
