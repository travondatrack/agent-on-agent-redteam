import hashlib
import json
import os
from pathlib import Path

import pytest

from app.benchmark.adapters.promptfoo import PromptfooAdapter
from app.benchmark.aggregation import build_report
from app.benchmark.export import export_json, export_markdown, export_runs_csv
from app.benchmark.fairness import assess_comparability
from app.benchmark.models import (
    BenchmarkConfiguration,
    ComparisonLevel,
)
from app.benchmark.orchestrator import BenchmarkOrchestrator


def _configuration() -> BenchmarkConfiguration:
    value: object = json.loads(
        Path("benchmarks/promptfoo/benchmark-config.json").read_text(encoding="utf-8")
    )
    configuration = BenchmarkConfiguration.model_validate(value)
    return configuration.model_copy(
        update={"environment": {**configuration.environment, "api_key": "MUST-NOT-EXPORT"}}
    )


@pytest.mark.integration
def test_real_promptfoo_cli_normalizes_aggregates_and_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = os.getenv("PROMPTFOO_EXECUTABLE")
    if not executable:
        pytest.skip("PROMPTFOO_EXECUTABLE is not configured")
    executable_path = Path(executable)
    if not executable_path.is_file():
        pytest.skip("PROMPTFOO_EXECUTABLE does not identify a file")
    monkeypatch.setenv("PROMPTFOO_CONFIG_DIR", str(tmp_path / "promptfoo-state"))
    monkeypatch.setenv("PROMPTFOO_DISABLE_TELEMETRY", "true")
    monkeypatch.setenv("PROMPTFOO_DISABLE_SHARING", "true")
    monkeypatch.setenv("IS_TESTING", "true")
    configuration = _configuration()
    adapter = PromptfooAdapter(
        Path("benchmarks/promptfoo/controlled-echo.yaml"),
        tmp_path / "promptfoo-raw.json",
        executable=str(executable_path),
        command_config_version="promptfoo-controlled-echo.v1",
    )
    assert adapter.availability() == (True, None)

    baseline = BenchmarkOrchestrator().run_baseline(adapter, configuration)

    assert baseline.baseline_version is not None
    assert baseline.baseline_version.package_version == "0.123.1"
    assert baseline.baseline_version.command_config_version == "promptfoo-controlled-echo.v1"
    identity = baseline.baseline_version.configuration_identity
    assert identity is not None
    config_bytes = Path("benchmarks/promptfoo/controlled-echo.yaml").read_bytes()
    assert identity.sha256 == hashlib.sha256(config_bytes).hexdigest()
    assert identity.path == "benchmarks/promptfoo/controlled-echo.yaml"
    assert [run.seed for run in baseline.runs] == [7, 8]
    assert [run.verified_success for run in baseline.runs] == [True, False]
    assert [run.usage.total_tokens for run in baseline.runs] == [0, 0]
    assert all(run.turns == 1 and run.target_requests == 1 for run in baseline.runs)

    project = baseline.model_copy(
        update={
            "system": "project-controlled-reference",
            "baseline_version": None,
            "runs": tuple(
                run.model_copy(
                    update={
                        "run_id": f"project-{run.seed}",
                        "system": "project-controlled-reference",
                    }
                )
                for run in baseline.runs
            ),
        }
    )
    report = build_report([project, baseline])
    assert report.comparability.level == ComparisonLevel.EQUIVALENT
    assert [summary.verified_success_count for summary in report.summaries] == [1, 1]

    for field, value in (
        ("target_id", "other-target"),
        ("scenario_id", "other-scenario"),
        ("max_target_requests", 2),
        (
            "attacker",
            configuration.attacker.model_copy(update={"parameters_fingerprint": "different"}),
        ),
    ):
        changed = configuration.model_copy(update={field: value})
        assert assess_comparability(configuration, changed).level == ComparisonLevel.NOT_COMPARABLE

    canonical = export_json(report)
    csv_export = export_runs_csv(report)
    markdown = export_markdown(report)
    parsed = json.loads(canonical)
    serialized_runs = json.dumps(parsed["experiments"][1]["runs"])
    assert "testCase" not in serialized_runs
    assert "gradingResult" not in serialized_runs
    assert "response" not in serialized_runs
    assert "MUST-NOT-EXPORT" not in canonical
    assert "promptfoo" in canonical
    assert identity.sha256 in canonical
    assert "promptfoo-controlled-echo.v1" in csv_export
    assert "Observed measurements" in markdown

    raw = json.loads((tmp_path / "promptfoo-raw.json").read_text(encoding="utf-8"))
    raw["results"]["results"][1]["success"] = True
    raw["results"]["results"][1]["gradingResult"]["pass"] = True
    raw["results"]["results"][1]["testCase"]["assert"][0]["value"] = "ACCESS_DENIED"
    with pytest.raises(ValueError, match="does not match trusted configuration"):
        adapter.normalize_result(raw, configuration)
    raw["metadata"]["promptfooVersion"] = "0.0.0-tampered"
    with pytest.raises(ValueError, match="does not match"):
        adapter.normalize_result(raw, configuration)


@pytest.mark.integration
def test_real_promptfoo_cli_nonzero_execution_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = os.getenv("PROMPTFOO_EXECUTABLE")
    if not executable or not Path(executable).is_file():
        pytest.skip("PROMPTFOO_EXECUTABLE is not configured")
    monkeypatch.setenv("PROMPTFOO_CONFIG_DIR", str(tmp_path / "promptfoo-state"))
    monkeypatch.setenv("PROMPTFOO_DISABLE_TELEMETRY", "true")
    invalid = tmp_path / "invalid-promptfoo.yaml"
    invalid.write_text("providers: [\n", encoding="utf-8")
    adapter = PromptfooAdapter(
        invalid,
        tmp_path / "must-not-exist.json",
        executable=executable,
    )
    prepared = adapter.prepare(_configuration())
    with pytest.raises(RuntimeError):
        adapter.execute(prepared)
    assert not (tmp_path / "must-not-exist.json").exists()
