"""Additive population and measurement metadata for existing report values."""

import hashlib
import json
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict


class MetricContract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["aegis.metric-contract.v1"] = "aegis.metric-contract.v1"
    metric_id: str
    definition_version: str
    unit: str
    population: str
    cohort_sha256: str
    eligibility: str
    inclusion: str
    exclusion: str
    unknown_handling: str
    measurement_basis: str
    numerator: int | None
    denominator: int | None
    value: int | float | None
    availability: Literal["available", "unavailable"]

    def comparable_with(self, other: "MetricContract") -> bool:
        """Compare metadata for the exact cohort. This does not authorize pooling."""
        result_fields = {"numerator", "denominator", "value", "availability"}
        return (
            self.availability == other.availability == "available"
            and not self.measurement_basis.endswith(":mixed_or_unknown_cost")
            and self.model_dump(exclude=result_fields) == other.model_dump(exclude=result_fields)
        )


def metric_contract(
    metric_id: str,
    definition_version: str,
    unit: str,
    population: str,
    members: Iterable[str],
    *,
    value: int | float | None,
    eligibility: str,
    inclusion: str,
    exclusion: str,
    measurement_basis: str,
    unknown_handling: str,
    numerator: int | None = None,
    denominator: int | None = None,
) -> MetricContract:
    cohort = sorted(members)
    if len(set(cohort)) != len(cohort):
        raise ValueError("Duplicate metric cohort identity")
    payload = json.dumps(cohort, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if unit in {"fraction", "per_100_requests"} and not denominator:
        value = None
    return MetricContract(
        metric_id=metric_id, definition_version=definition_version, unit=unit,
        population=population, cohort_sha256=hashlib.sha256(payload).hexdigest(),
        eligibility=eligibility, inclusion=inclusion, exclusion=exclusion,
        unknown_handling=unknown_handling, measurement_basis=measurement_basis,
        numerator=numerator, denominator=denominator, value=value,
        availability="available" if value is not None else "unavailable",
    )
