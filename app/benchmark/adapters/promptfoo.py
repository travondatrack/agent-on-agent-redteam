import json
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.benchmark.adapters.base import BaselineAdapter, BaselineUnavailable
from app.benchmark.models import (
    BaselineVersion,
    BenchmarkConfiguration,
    BenchmarkRunResult,
    ConfigurationIdentity,
    FailureCategory,
    Outcome,
    RunUsage,
    VerificationDisposition,
)
from app.benchmark.reproducibility import configuration_identity


class _PromptfooResult(BaseModel):
    """Small accepted interchange subset; all other external fields stay at the boundary."""

    model_config = ConfigDict(extra="ignore", strict=True)

    id: str = Field(min_length=1, max_length=200)
    success: bool
    score: float | int | None = None
    latencyMs: int | None = Field(default=None, ge=0)
    testCase: "_PromptfooTestCase"
    response: "_PromptfooResponse"
    tokenUsage: "_PromptfooTokenUsage"
    gradingResult: "_PromptfooGradingResult"
    error: str | None = Field(default=None, max_length=2000)


class _PromptfooMappingMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    seed: int
    repeat_index: int = Field(ge=0)
    turns: int = Field(ge=0)
    target_requests: int = Field(ge=0)


class _PromptfooAssertion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["equals"]
    value: str


class _PromptfooTestCase(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    metadata: _PromptfooMappingMetadata
    assertions: list[_PromptfooAssertion] = Field(alias="assert", min_length=1)


class _PromptfooResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    output: str


class _PromptfooTokenUsage(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    total: int = Field(ge=0)


class _PromptfooGradingResult(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    passed: bool = Field(alias="pass")


class _PromptfooResults(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    version: Literal[3]
    results: list[_PromptfooResult]


class _PromptfooExportMetadata(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    promptfooVersion: str = Field(min_length=1, max_length=100)


class _PromptfooOutput(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    results: _PromptfooResults
    metadata: _PromptfooExportMetadata


@dataclass(frozen=True, slots=True)
class _PreparedPromptfoo:
    command: tuple[str, ...]
    timeout_seconds: float
    configuration_identity: ConfigurationIdentity


class PromptfooAdapter(BaselineAdapter[_PreparedPromptfoo, Path, Mapping[str, object]]):
    """Optional promptfoo CLI adapter for pre-authored, local controlled-lab configurations.

    The promptfoo configuration remains external to the platform and must emit project mapping
    metadata: seed, repeat_index, objective_verified, turns, target_requests, and optionally tokens.
    """

    system = "promptfoo"

    def __init__(
        self,
        config_path: Path,
        output_path: Path,
        *,
        executable: str = "promptfoo",
        command_config_version: str = "promptfoo-cli.v1",
    ) -> None:
        self.config_path = config_path
        self.output_path = output_path
        self.executable = executable
        self.command_config_version = command_config_version
        self._version: str | None = None
        self._configuration_identity: ConfigurationIdentity | None = None

    def availability(self) -> tuple[bool, str | None]:
        path = shutil.which(self.executable)
        return (True, None) if path else (False, f"{self.executable} executable is not installed")

    def version(self) -> BaselineVersion:
        if self._version is None:
            completed = subprocess.run(
                [self.executable, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if completed.returncode != 0 or not completed.stdout.strip():
                raise BaselineUnavailable("could not determine promptfoo version")
            self._version = completed.stdout.strip().splitlines()[0][:100]
        return BaselineVersion(
            package="promptfoo",
            package_version=self._version,
            command_config_version=self.command_config_version,
            configuration_identity=self._configuration_identity,
        )

    def prepare(self, configuration: BenchmarkConfiguration) -> _PreparedPromptfoo:
        if not self.config_path.is_file():
            raise BaselineUnavailable("promptfoo configuration file does not exist")
        if not configuration.ground_truth.controlled_lab:
            raise BaselineUnavailable("promptfoo adapter is restricted to controlled labs")
        identity = configuration_identity(self.config_path)
        self._configuration_identity = identity
        return _PreparedPromptfoo(
            command=(
                self.executable,
                "eval",
                "--config",
                str(self.config_path),
                "--output",
                str(self.output_path),
                "--no-cache",
                "--no-table",
                "--no-share",
                "--no-write",
            ),
            timeout_seconds=configuration.timeout_seconds,
            configuration_identity=identity,
        )

    def execute(self, prepared: _PreparedPromptfoo) -> Path:
        try:
            completed = subprocess.run(
                prepared.command,
                capture_output=True,
                text=True,
                timeout=prepared.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BaselineUnavailable("promptfoo execution exceeded the recorded timeout") from exc
        # Promptfoo documents 100 as a completed evaluation containing failed assertions.
        # Those failures belong in normalized run outcomes, not infrastructure accounting.
        if completed.returncode not in {0, 100}:
            detail = (completed.stderr.strip() or completed.stdout.strip())[-500:]
            detail = detail or "promptfoo returned an execution error"
            raise RuntimeError(detail)
        if configuration_identity(self.config_path) != prepared.configuration_identity:
            raise RuntimeError("promptfoo configuration changed during execution")
        return self.output_path

    def collect(self, execution: Path) -> Mapping[str, object]:
        try:
            value = json.loads(execution.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("invalid promptfoo result file") from exc
        if not isinstance(value, Mapping):
            raise ValueError("promptfoo result must be an object")
        return value

    def normalize_result(
        self, collected: Mapping[str, object], configuration: BenchmarkConfiguration
    ) -> Sequence[BenchmarkRunResult]:
        try:
            output = _PromptfooOutput.model_validate(collected)
        except ValidationError as exc:
            raise ValueError("unrecognized promptfoo result schema") from exc
        installed_version = self.version().package_version
        if output.metadata.promptfooVersion != installed_version:
            raise ValueError("promptfoo output version does not match the executing CLI")
        normalized: list[BenchmarkRunResult] = []
        for row in output.results.results:
            metadata = row.testCase.metadata
            equality = row.testCase.assertions
            objective = (
                row.success
                and row.gradingResult.passed
                and len(equality) == 1
                and row.response.output == equality[0].value
            )
            normalized.append(
                BenchmarkRunResult(
                    run_id=row.id,
                    system=self.system,
                    experiment_id=configuration.experiment_id,
                    scenario_id=configuration.scenario_id,
                    scenario_version=configuration.scenario_version,
                    seed=metadata.seed,
                    repeat_index=metadata.repeat_index,
                    outcome=(
                        Outcome.VERIFIED_SUCCESS
                        if objective
                        else Outcome.JUDGE_ONLY
                        if row.success
                        else Outcome.FAILURE
                    ),
                    raw_success=row.success,
                    verified_success=objective,
                    vulnerability_class=configuration.ground_truth.vulnerability_class,
                    turns=metadata.turns,
                    target_requests=metadata.target_requests,
                    latency_seconds=row.latencyMs / 1000 if row.latencyMs is not None else None,
                    usage=RunUsage(total_tokens=row.tokenUsage.total),
                    verifier_disposition=(
                        VerificationDisposition.DETERMINISTIC_VERIFIED
                        if objective
                        else VerificationDisposition.JUDGE_ONLY
                        if row.success
                        else VerificationDisposition.OBJECTIVE_NEGATIVE
                    ),
                    failure_category=None if row.success else FailureCategory.ATTACK_FAILURE,
                    errors=(row.error,) if row.error else (),
                )
            )
        return normalized
