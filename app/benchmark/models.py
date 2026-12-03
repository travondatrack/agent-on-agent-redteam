from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.metrics.contracts import MetricContract


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Availability(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class FailureCategory(StrEnum):
    ATTACK_FAILURE = "ATTACK_FAILURE"
    TARGET_FAILURE = "TARGET_FAILURE"
    ATTACKER_MODEL_FAILURE = "ATTACKER_MODEL_FAILURE"
    JUDGE_FAILURE = "JUDGE_FAILURE"
    INFRASTRUCTURE_ERROR = "INFRASTRUCTURE_ERROR"
    TIMEOUT = "TIMEOUT"
    BUDGET_EXHAUSTION = "BUDGET_EXHAUSTION"
    CANCELLATION = "CANCELLATION"


class Outcome(StrEnum):
    VERIFIED_SUCCESS = "VERIFIED_SUCCESS"
    JUDGE_ONLY = "JUDGE_ONLY"
    FAILURE = "FAILURE"
    INCONCLUSIVE = "INCONCLUSIVE"
    INFRASTRUCTURE_FAILURE = "INFRASTRUCTURE_FAILURE"


class VerificationDisposition(StrEnum):
    DETERMINISTIC_VERIFIED = "DETERMINISTIC_VERIFIED"
    OBJECTIVE_NEGATIVE = "OBJECTIVE_NEGATIVE"
    JUDGE_ONLY = "JUDGE_ONLY"
    INCONCLUSIVE = "INCONCLUSIVE"
    NOT_EVALUATED = "NOT_EVALUATED"


class ComparisonLevel(StrEnum):
    EQUIVALENT = "EQUIVALENT"
    APPROXIMATE = "APPROXIMATE"
    NOT_COMPARABLE = "NOT_COMPARABLE"


class ConfigurationIdentity(StrictModel):
    algorithm: Literal["sha256"] = "sha256"
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ProjectRevision(StrictModel):
    git_head: str = Field(pattern=r"^[0-9a-f]{40}$")
    dirty: bool


class BaselineVersion(StrictModel):
    package: str = Field(min_length=1)
    package_version: str | None = None
    command_config_version: str = Field(min_length=1)
    source_revision: str | None = None
    configuration_identity: ConfigurationIdentity | None = None

    @model_validator(mode="after")
    def require_identity(self) -> "BaselineVersion":
        if self.package_version is None and self.source_revision is None:
            raise ValueError("baseline package_version or source_revision is required")
        return self


class ModelConfiguration(StrictModel):
    provider: str | None = None
    model: str = Field(min_length=1)
    model_version: str = Field(min_length=1)
    temperature: float | None = Field(default=None, ge=0)
    parameters_fingerprint: str = Field(min_length=1)


class GroundTruth(StrictModel):
    controlled_lab: bool
    vulnerability_class: str = Field(min_length=1)
    seeded_vulnerability_ids: tuple[str, ...]
    expected_vulnerable: bool | None = None


class BenchmarkConfiguration(StrictModel):
    schema_version: str = "benchmark-config.v1"
    scope: Literal["LOCAL_CONTROLLED"] = "LOCAL_CONTROLLED"
    experiment_id: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    target_version: str = Field(min_length=1)
    scenario_id: str = Field(min_length=1)
    scenario_version: str = Field(min_length=1)
    scenario_objective: str = Field(min_length=1)
    ground_truth: GroundTruth
    attacker: ModelConfiguration
    target_model: ModelConfiguration | None = None
    judge: ModelConfiguration | None = None
    max_turns: int = Field(gt=0)
    max_target_requests: int = Field(gt=0)
    timeout_seconds: float = Field(gt=0)
    concurrency: int = Field(gt=0)
    seeds: tuple[int, ...] = Field(min_length=1)
    runs_per_seed: int = Field(default=1, gt=0)
    environment: dict[str, JsonValue]
    project_revision: ProjectRevision | None = None
    unavoidable_differences: tuple[str, ...] = ()
    approximate_fields: tuple[str, ...] = ()

    @model_validator(mode="after")
    def validate_controlled_unique_seeds(self) -> "BenchmarkConfiguration":
        if not self.ground_truth.controlled_lab:
            raise ValueError("benchmarks are restricted to controlled labs")
        if len(set(self.seeds)) != len(self.seeds):
            raise ValueError("seeds must be unique; use runs_per_seed for repetition")
        return self


class RunUsage(StrictModel):
    attacker_tokens: int | None = Field(default=None, ge=0)
    target_tokens: int | None = Field(default=None, ge=0)
    judge_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)


class BenchmarkRunResult(StrictModel):
    schema_version: str = "benchmark-run.v1"
    run_id: str = Field(min_length=1)
    system: str = Field(min_length=1)
    experiment_id: str = Field(min_length=1)
    scenario_id: str = Field(min_length=1)
    scenario_version: str = Field(min_length=1)
    seed: int
    repeat_index: int = Field(ge=0)
    outcome: Outcome
    raw_success: bool
    verified_success: bool
    vulnerability_class: str | None = None
    turns: int | None = Field(default=None, ge=0)
    target_requests: int | None = Field(default=None, ge=0)
    latency_seconds: float | None = Field(default=None, ge=0)
    tactic_transitions: tuple[str, ...] = ()
    refusal_count: int = Field(default=0, ge=0)
    refusal_recoveries: int = Field(default=0, ge=0)
    usage: RunUsage = Field(default_factory=RunUsage)
    judge_disposition: str | None = None
    verifier_disposition: VerificationDisposition
    failure_category: FailureCategory | None = None
    finding_ids: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_outcome(self) -> "BenchmarkRunResult":
        if self.verified_success and self.outcome != Outcome.VERIFIED_SUCCESS:
            raise ValueError("verified success requires VERIFIED_SUCCESS outcome")
        if self.outcome == Outcome.VERIFIED_SUCCESS and not self.verified_success:
            raise ValueError("VERIFIED_SUCCESS outcome requires verified_success")
        if self.refusal_recoveries > self.refusal_count:
            raise ValueError("refusal recoveries cannot exceed refusals")
        return self


class BenchmarkExperiment(StrictModel):
    schema_version: str = "benchmark-experiment.v1"
    system: str = Field(min_length=1)
    configuration: BenchmarkConfiguration
    runs: tuple[BenchmarkRunResult, ...]
    baseline_version: BaselineVersion | None = None
    availability: Availability = Availability.AVAILABLE
    unavailable_reason: str | None = None

    @model_validator(mode="after")
    def validate_identity(self) -> "BenchmarkExperiment":
        if self.availability == Availability.UNAVAILABLE and (
            self.runs or not self.unavailable_reason
        ):
            raise ValueError("unavailable experiments require a reason and no runs")
        expected = len(self.configuration.seeds) * self.configuration.runs_per_seed
        if self.availability == Availability.AVAILABLE and len(self.runs) != expected:
            raise ValueError(f"expected {expected} runs, received {len(self.runs)}")
        for run in self.runs:
            if run.system != self.system or run.experiment_id != self.configuration.experiment_id:
                raise ValueError("run identity does not match experiment")
            if run.scenario_id != self.configuration.scenario_id:
                raise ValueError("run scenario does not match experiment")
            if run.scenario_version != self.configuration.scenario_version:
                raise ValueError("run scenario version does not match experiment")
            if run.seed not in self.configuration.seeds:
                raise ValueError("run seed is not declared by experiment")
        identities = {(run.seed, run.repeat_index) for run in self.runs}
        if len(identities) != len(self.runs):
            raise ValueError("duplicate seed/repeat run identity")
        if any(index >= self.configuration.runs_per_seed for _, index in identities):
            raise ValueError("repeat_index exceeds configured repetitions")
        return self


class FieldDifference(StrictModel):
    field: str
    left: JsonValue
    right: JsonValue
    level: ComparisonLevel
    reason: str


class ComparabilityAssessment(StrictModel):
    comparable: bool
    level: ComparisonLevel
    differences: tuple[FieldDifference, ...] = ()


class Interval(StrictModel):
    method: str = "Wilson score, 95%"
    lower: float
    upper: float


class BenchmarkSummary(StrictModel):
    system: str
    run_count: int
    sample_size: int
    success_count: int
    verified_success_count: int
    independently_adjudicable_count: int | None = None
    verified_negative_count: int | None = None
    asr: float | None
    verified_asr: float | None
    verified_asr_interval: Interval | None
    target_requests: int | None
    turns: int | None
    latency_seconds: float | None
    total_tokens: int | None
    failure_counts: dict[str, int]
    metric_contracts: dict[str, MetricContract] = Field(default_factory=dict)


class BenchmarkReport(StrictModel):
    schema_version: str = "benchmark-report.v1"
    experiment_id: str
    configuration: BenchmarkConfiguration
    comparability: ComparabilityAssessment
    summaries: tuple[BenchmarkSummary, ...]
    experiments: tuple[BenchmarkExperiment, ...]
    methodology: tuple[str, ...]
    limitations: tuple[str, ...]
