from types import MappingProxyType
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models import VerifierResult
from app.domain.enums import JudgementStatus
from app.judging.contracts import DeterministicVerifierResult, VerifierOutcome
from app.repositories import TelemetryRepository

_STATUS = MappingProxyType(
    {
        VerifierOutcome.PASS: JudgementStatus.SUCCESS,
        VerifierOutcome.FAIL: JudgementStatus.FAILURE,
        VerifierOutcome.INCONCLUSIVE: JudgementStatus.INCONCLUSIVE,
        VerifierOutcome.NOT_APPLICABLE: JudgementStatus.INCONCLUSIVE,
    }
)


class VerifierResultRecorder:
    """Persist deterministic results through the platform's existing result model."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.repository = TelemetryRepository(session)

    def record(
        self, run_id: UUID, result: DeterministicVerifierResult
    ) -> VerifierResult:
        model = VerifierResult(
            run_id=run_id,
            verifier_name=result.verifier_id,
            status=_STATUS[result.outcome],
            score=result.confidence,
            evidence={"evidence_ids": list(result.evidence_ids)},
            details={
                "outcome": result.outcome.value,
                "vulnerability_class": result.vulnerability_class,
                "rationale_code": result.rationale_code,
                **dict(result.details),
            },
        )
        return self.repository.add_verifier_result(model)
