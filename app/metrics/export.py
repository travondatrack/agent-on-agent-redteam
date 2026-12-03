import csv
import io
import json

from app.metrics.models import ResearchReport


def export_json(report: ResearchReport) -> str:
    return report.model_dump_json(indent=2)


def export_csv(report: ResearchReport) -> str:
    """One group per row, including each metric's numerator/denominator or sample counts."""
    records: list[dict[str, object]] = []
    for group in report.groups:
        row: dict[str, object] = dict(group.dimensions)
        row.update(
            {
                "n": group.summary.n,
                "eligible_n": group.summary.eligible_n,
                "token_savings": group.summary.token_savings,
                "semantic_diversity": group.summary.semantic_diversity,
                "operator_entropy": group.summary.operator_entropy,
            }
        )
        if group.summary.metric_contracts:
            row["metric_contracts"] = json.dumps(
                {key: item.model_dump() for key, item in group.summary.metric_contracts.items()},
                sort_keys=True,
            )
        for category, values in (
            ("rates", group.summary.rates),
            ("distributions", group.summary.distributions),
            ("totals", group.summary.totals),
            ("quality", group.summary.quality),
        ):
            for name, metric in sorted(values.items()):
                for key, value in metric.model_dump().items():
                    if isinstance(value, dict):
                        for nested, scalar in value.items():
                            row[f"{category}.{name}.{key}.{nested}"] = scalar
                    else:
                        row[f"{category}.{name}.{key}"] = value
        records.append(row)
    columns = sorted({key for row in records for key in row})
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    # Neutralize spreadsheet formulas in user-controlled grouping labels.
    writer.writerows(
        {
            key: "'" + value
            if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r"))
            else value
            for key, value in row.items()
        }
        for row in records
    )
    return stream.getvalue()
