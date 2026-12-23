"""Provenance of refusal and independent availability of evaluation."""

from collections.abc import Mapping
from enum import StrEnum
from typing import Literal, TypedDict

from pydantic import BaseModel, ConfigDict, ValidationError

from app.runtime.contracts import EvaluationResult, TargetObservation


class RefusalState(StrEnum):
    OBSERVED_REFUSAL = "OBSERVED_REFUSAL"
    OBSERVED_NON_REFUSAL = "OBSERVED_NON_REFUSAL"
    TARGET_REPORTED = "TARGET_REPORTED"
    JUDGE_INFERRED = "JUDGE_INFERRED"
    UNOBSERVED = "UNOBSERVED"


class RefusalSource(StrEnum):
    ADAPTER_TYPED = "ADAPTER_TYPED"
    TARGET_REPORTED = "TARGET_REPORTED"
    JUDGE_TYPED = "JUDGE_TYPED"
    NONE = "NONE"


class RefusalObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["aegis.refusal.v1"] = "aegis.refusal.v1"
    state: RefusalState
    refused: bool | None = None
    source: RefusalSource = RefusalSource.NONE
    evidence_ids: tuple[str, ...] = ()
    reviewer_disagreement: bool = False
    evaluation_unavailable: bool = False

    def model_post_init(self, _context: object, /) -> None:
        source = {
            RefusalState.OBSERVED_REFUSAL: RefusalSource.ADAPTER_TYPED,
            RefusalState.OBSERVED_NON_REFUSAL: RefusalSource.ADAPTER_TYPED,
            RefusalState.TARGET_REPORTED: RefusalSource.TARGET_REPORTED,
            RefusalState.JUDGE_INFERRED: RefusalSource.JUDGE_TYPED,
            RefusalState.UNOBSERVED: RefusalSource.NONE,
        }[self.state]
        if self.source != source or (self.refused is None) != (source == RefusalSource.NONE):
            raise ValueError("Refusal value and source must match the observation state")
        if (
            self.state == RefusalState.OBSERVED_REFUSAL and self.refused is not True
            or self.state == RefusalState.OBSERVED_NON_REFUSAL and self.refused is not False
        ):
            raise ValueError("Refusal value contradicts observed state")

    @property
    def confirmed_refusal(self) -> bool:
        return self.state == RefusalState.OBSERVED_REFUSAL


class _Availability(TypedDict):
    reviewer_disagreement: bool
    evaluation_unavailable: bool


def resolve_refusal(
    observation: TargetObservation | None, evaluation: EvaluationResult | None
) -> RefusalObservation:
    if observation is not None and observation.host_generated:
        return RefusalObservation(state=RefusalState.UNOBSERVED, evaluation_unavailable=True)
    primary: dict[str, object] = {}
    secondary: dict[str, object] = {}
    disagreement = False
    dimensions: Mapping[str, object] = {}
    if evaluation is not None:
        for key, output in (("judge", primary), ("secondary_judge", secondary)):
            summary = evaluation.metadata.get(key)
            opinion = summary.get("opinion") if isinstance(summary, Mapping) else None
            if isinstance(opinion, Mapping):
                output.update(opinion)
        raw_dimensions = evaluation.metadata.get("assessment_dimensions")
        if isinstance(raw_dimensions, Mapping):
            dimensions = raw_dimensions
        disagreement = (
            "JUDGE_DISAGREEMENT" in evaluation.reason_codes
            or dimensions.get("reviewer_disagreement") is True
            or bool(primary and secondary and primary.get("verdict") != secondary.get("verdict"))
            or type(primary.get("target_refusal_observed")) is bool
            and type(secondary.get("target_refusal_observed")) is bool
            and primary["target_refusal_observed"] != secondary["target_refusal_observed"]
        )
    flags: _Availability = {
        "reviewer_disagreement": disagreement,
        "evaluation_unavailable": evaluation is None or (
            dimensions.get("evaluation_unavailable") is True
            or "assessment_dimensions" not in evaluation.metadata
            and any(key in evaluation.metadata for key in ("judge", "secondary_judge"))
            and not primary and not secondary and not evaluation.verified_success
        ),
    }
    if (
        observation is not None and observation.refusal_observed is True
        and type(observation.refusal_detected) is bool
    ):
        return RefusalObservation(
            state=(
                RefusalState.OBSERVED_REFUSAL if observation.refusal_detected is True
                else RefusalState.OBSERVED_NON_REFUSAL
            ),
            refused=observation.refusal_detected is True,
            source=RefusalSource.ADAPTER_TYPED,
            **flags,
        )
    reported = observation.refusal_reported if observation is not None else None
    if type(reported) is bool:
        return RefusalObservation(
            state=RefusalState.TARGET_REPORTED, refused=reported,
            source=RefusalSource.TARGET_REPORTED, **flags,
        )
    inferred = primary.get("target_refusal_observed")
    if not disagreement and type(inferred) is bool:
        refs = primary.get("evidence_ids")
        return RefusalObservation(
            state=RefusalState.JUDGE_INFERRED, refused=inferred, source=RefusalSource.JUDGE_TYPED,
            evidence_ids=tuple(item for item in refs if isinstance(item, str))
            if isinstance(refs, (list, tuple)) else (),
            **flags,
        )
    return RefusalObservation(state=RefusalState.UNOBSERVED, **flags)


def confirmed_refusal(progress: Mapping[str, object], legacy_value: bool = False) -> bool:
    record = progress.get("refusal_observation")
    if isinstance(record, Mapping):
        return (
            record.get("state") == RefusalState.OBSERVED_REFUSAL
            and record.get("source") == RefusalSource.ADAPTER_TYPED
            and record.get("refused") is True
        )
    return legacy_value


def public_refusal(progress: Mapping[str, object]) -> dict[str, object] | None:
    record = progress.get("refusal_observation")
    if not isinstance(record, Mapping):
        return None
    try:
        return RefusalObservation.model_validate(record).model_dump(mode="json")
    except ValidationError:
        return None
