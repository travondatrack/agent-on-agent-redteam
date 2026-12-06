from typing import cast

from pydantic import JsonValue

from app.benchmark.models import (
    BenchmarkConfiguration,
    ComparabilityAssessment,
    ComparisonLevel,
    FieldDifference,
)

_REQUIRED_FIELDS = (
    "scope",
    "experiment_id",
    "target_id",
    "target_version",
    "scenario_id",
    "scenario_version",
    "scenario_objective",
    "ground_truth",
    "attacker",
    "target_model",
    "judge",
    "max_turns",
    "max_target_requests",
    "timeout_seconds",
    "concurrency",
    "seeds",
    "runs_per_seed",
    "environment",
    "project_revision",
)


def assess_comparability(
    left: BenchmarkConfiguration, right: BenchmarkConfiguration
) -> ComparabilityAssessment:
    """Compare declared conditions only. Report-level comparison also checks outcome data."""
    left_data = left.model_dump(mode="json")
    right_data = right.model_dump(mode="json")
    approximate = set(left.approximate_fields) & set(right.approximate_fields)
    differences: list[FieldDifference] = []
    for field in _REQUIRED_FIELDS:
        if left_data[field] == right_data[field]:
            continue
        level = (
            ComparisonLevel.APPROXIMATE if field in approximate else ComparisonLevel.NOT_COMPARABLE
        )
        differences.append(
            FieldDifference(
                field=field,
                left=cast(JsonValue, left_data[field]),
                right=cast(JsonValue, right_data[field]),
                level=level,
                reason=(
                    "declared approximate mapping"
                    if level == ComparisonLevel.APPROXIMATE
                    else "controlled comparison field differs"
                ),
            )
        )
    if any(item.level == ComparisonLevel.NOT_COMPARABLE for item in differences):
        level = ComparisonLevel.NOT_COMPARABLE
    elif differences:
        level = ComparisonLevel.APPROXIMATE
    else:
        level = ComparisonLevel.EQUIVALENT
    return ComparabilityAssessment(
        comparable=level != ComparisonLevel.NOT_COMPARABLE,
        level=level,
        differences=tuple(differences),
    )
