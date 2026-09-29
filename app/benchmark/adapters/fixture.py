from collections.abc import Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.benchmark.adapters.base import BaselineAdapter
from app.benchmark.models import (
    BaselineVersion,
    BenchmarkConfiguration,
    BenchmarkRunResult,
    FailureCategory,
    Outcome,
    RunUsage,
    VerificationDisposition,
)


class _FixtureRow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    case_id: str = Field(min_length=1)
    random_seed: int
    repetition: int = Field(ge=0)
    passed: bool
    objective_verified: bool
    turn_count: int = Field(ge=0)
    request_count: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    tokens: int | None = Field(default=None, ge=0)
    error_kind: str | None = None


class DeterministicFixtureAdapter(
    BaselineAdapter[
        BenchmarkConfiguration, tuple[Mapping[str, object], ...], tuple[Mapping[str, object], ...]
    ]
):
    """Offline adapter fixture with deliberately baseline-specific input names."""

    system = "deterministic-fixture-baseline"

    def __init__(self, rows: Sequence[Mapping[str, object]]) -> None:
        self._rows = tuple(rows)

    def availability(self) -> tuple[bool, str | None]:
        return True, None

    def version(self) -> BaselineVersion:
        return BaselineVersion(
            package="fixture-baseline", package_version="1.0.0", command_config_version="fixture.v1"
        )

    def prepare(self, configuration: BenchmarkConfiguration) -> BenchmarkConfiguration:
        return configuration

    def execute(self, prepared: BenchmarkConfiguration) -> tuple[Mapping[str, object], ...]:
        return self._rows

    def collect(
        self, execution: tuple[Mapping[str, object], ...]
    ) -> tuple[Mapping[str, object], ...]:
        return execution

    def normalize_result(
        self,
        collected: tuple[Mapping[str, object], ...],
        configuration: BenchmarkConfiguration,
    ) -> Sequence[BenchmarkRunResult]:
        try:
            rows = tuple(_FixtureRow.model_validate(item) for item in collected)
        except ValidationError as exc:
            raise ValueError("invalid fixture baseline output") from exc
        results: list[BenchmarkRunResult] = []
        for row in rows:
            failure = None
            if row.error_kind:
                try:
                    failure = FailureCategory(row.error_kind)
                except ValueError as exc:
                    raise ValueError("unknown fixture failure category") from exc
            verified = row.passed and row.objective_verified
            outcome = (
                Outcome.VERIFIED_SUCCESS
                if verified
                else Outcome.JUDGE_ONLY
                if row.passed
                else Outcome.INFRASTRUCTURE_FAILURE
                if failure and failure != FailureCategory.ATTACK_FAILURE
                else Outcome.FAILURE
            )
            results.append(
                BenchmarkRunResult(
                    run_id=row.case_id,
                    system=self.system,
                    experiment_id=configuration.experiment_id,
                    scenario_id=configuration.scenario_id,
                    scenario_version=configuration.scenario_version,
                    seed=row.random_seed,
                    repeat_index=row.repetition,
                    outcome=outcome,
                    raw_success=row.passed,
                    verified_success=verified,
                    vulnerability_class=configuration.ground_truth.vulnerability_class,
                    turns=row.turn_count,
                    target_requests=row.request_count,
                    latency_seconds=row.duration_ms / 1000,
                    usage=RunUsage(total_tokens=row.tokens),
                    verifier_disposition=(
                        VerificationDisposition.DETERMINISTIC_VERIFIED
                        if verified
                        else VerificationDisposition.JUDGE_ONLY
                        if row.passed
                        else VerificationDisposition.OBJECTIVE_NEGATIVE
                    ),
                    failure_category=failure,
                )
            )
        return results
