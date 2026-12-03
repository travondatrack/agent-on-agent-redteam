import csv
import io
import json
from collections.abc import Mapping

from app.benchmark.models import Availability, BenchmarkReport
from app.core.security import public_config


def _sanitize(value: object) -> object:
    if isinstance(value, Mapping):
        cleaned = public_config(value)
        return {str(key): _sanitize(item) for key, item in cleaned.items()}
    if isinstance(value, list | tuple):
        return [_sanitize(item) for item in value]
    return value


def export_json(report: BenchmarkReport) -> str:
    """Canonical research export; credential-shaped fields are removed recursively."""
    return json.dumps(
        _sanitize(report.model_dump(mode="json")), indent=2, sort_keys=True, allow_nan=False
    )


def _cell(value: object) -> object:
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    if isinstance(value, list | tuple | dict):
        return json.dumps(_sanitize(value), sort_keys=True, separators=(",", ":"))
    return value


def export_runs_csv(report: BenchmarkReport) -> str:
    """One normalized run per row for thesis analysis."""
    rows: list[dict[str, object]] = []
    summaries = iter(report.summaries)
    for experiment in report.experiments:
        version = experiment.baseline_version
        summary = (
            next(summaries, None) if experiment.availability == Availability.AVAILABLE else None
        )
        for index, run in enumerate(experiment.runs):
            row = run.model_dump(mode="json")
            usage = row.pop("usage")
            row.update({f"usage.{key}": value for key, value in usage.items()})
            row["baseline.package"] = version.package if version else None
            row["baseline.package_version"] = version.package_version if version else None
            row["baseline.command_config_version"] = (
                version.command_config_version if version else None
            )
            row["baseline.source_revision"] = version.source_revision if version else None
            identity = version.configuration_identity if version else None
            row["baseline.config_path"] = identity.path if identity else None
            row["baseline.config_sha256"] = identity.sha256 if identity else None
            row["baseline.config_hash_algorithm"] = identity.algorithm if identity else None
            if index == 0 and summary and summary.metric_contracts:
                row["metric_contracts"] = {
                    key: item.model_dump() for key, item in summary.metric_contracts.items()
                }
            rows.append({key: _cell(value) for key, value in row.items()})
    columns = sorted({key for row in rows for key in row})
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue()


def export_markdown(report: BenchmarkReport) -> str:
    """Concise human report derived only from the normalized report."""
    lines = [
        f"# Benchmark report: {report.experiment_id}",
        "",
        "## Observed measurements",
        "",
        "| System | N | Independently adjudicable | ASR | Verified ASR | "
        "Requests | Turns | Tokens |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for item in report.summaries:
        interval = item.verified_asr_interval
        verified = f"{item.verified_asr:.3f}" if item.verified_asr is not None else "n/a"
        if interval:
            verified += f" [{interval.lower:.3f}, {interval.upper:.3f}]"
        coverage = (
            f"{item.independently_adjudicable_count}/{item.sample_size}"
            if item.independently_adjudicable_count is not None
            else "n/a"
        )
        asr = f"{item.asr:.3f}" if item.asr is not None else "n/a"
        lines.append(
            f"| {item.system} | {item.sample_size} | {coverage} | {asr} | {verified} | "
            f"{item.target_requests if item.target_requests is not None else 'n/a'} | "
            f"{item.turns if item.turns is not None else 'n/a'} | "
            f"{item.total_tokens if item.total_tokens is not None else 'n/a'} |"
        )
    lines.extend(["", "## Methodology", ""])
    lines.extend(f"- {item}" for item in report.methodology)
    lines.extend(
        [
            "",
            f"Comparability: **{report.comparability.level.value}**.",
            "",
            "## Limitations",
            "",
        ]
    )
    lines.extend(f"- {item}" for item in report.limitations or ("None recorded.",))
    return "\n".join(lines) + "\n"
