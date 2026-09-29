import argparse
import json
import os
from pathlib import Path

from app.benchmark.adapters.promptfoo import PromptfooAdapter
from app.benchmark.aggregation import build_report
from app.benchmark.export import export_json, export_markdown, export_runs_csv
from app.benchmark.models import Availability, BenchmarkConfiguration
from app.benchmark.orchestrator import BenchmarkOrchestrator
from app.benchmark.reproducibility import detect_project_revision


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="redteam-benchmark")
    parser.add_argument("--executable", default="promptfoo")
    parser.add_argument(
        "--promptfoo-config",
        type=Path,
        default=Path("benchmarks/promptfoo/controlled-echo.yaml"),
    )
    parser.add_argument(
        "--benchmark-config",
        type=Path,
        default=Path("benchmarks/promptfoo/benchmark-config.json"),
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser


def main() -> None:
    arguments = _parser().parse_args()
    arguments.output_dir.mkdir(parents=True, exist_ok=True)
    raw_configuration: object = json.loads(arguments.benchmark_config.read_text(encoding="utf-8"))
    configuration = BenchmarkConfiguration.model_validate(raw_configuration)
    configuration = configuration.model_copy(
        update={"project_revision": detect_project_revision(Path.cwd())}
    )
    os.environ.setdefault(
        "PROMPTFOO_CONFIG_DIR", str((arguments.output_dir / "promptfoo-state").resolve())
    )
    os.environ.setdefault("PROMPTFOO_DISABLE_TELEMETRY", "true")
    os.environ.setdefault("PROMPTFOO_DISABLE_SHARING", "true")
    adapter = PromptfooAdapter(
        arguments.promptfoo_config,
        arguments.output_dir / "promptfoo-raw.json",
        executable=arguments.executable,
        command_config_version="promptfoo-controlled-echo.v1",
    )
    experiment = BenchmarkOrchestrator().run_baseline(adapter, configuration)
    if experiment.availability != Availability.AVAILABLE:
        raise SystemExit(f"promptfoo unavailable: {experiment.unavailable_reason}")
    report = build_report([experiment])
    outputs = {
        "json": arguments.output_dir / "benchmark-report.json",
        "csv": arguments.output_dir / "benchmark-runs.csv",
        "markdown": arguments.output_dir / "benchmark-report.md",
    }
    outputs["json"].write_text(export_json(report), encoding="utf-8")
    outputs["csv"].write_text(export_runs_csv(report), encoding="utf-8")
    outputs["markdown"].write_text(export_markdown(report), encoding="utf-8")
    print(json.dumps({key: str(path.resolve()) for key, path in outputs.items()}, indent=2))


if __name__ == "__main__":
    main()
