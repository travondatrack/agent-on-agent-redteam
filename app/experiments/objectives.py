"""Generic bindings to application-owned, already validated verifier configuration."""

from collections.abc import Mapping
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field


class VerifierObjectiveContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    schema_version: Literal["verifier-objective.v1"] = "verifier-objective.v1"
    oracle_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$")
    source_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    scenario_id: str = Field(min_length=1)
    verifier_id: str = Field(min_length=1)
    ground_truth_key: str = Field(min_length=1)


class TrialObjectiveAssessor(Protocol):
    def __call__(
        self,
        attempts: list[dict[str, Any]],
        *,
        contract: Mapping[str, Any],
        inference: Mapping[str, Any],
        engineering: bool,
        trial_binding: Mapping[str, Any] | None,
    ) -> dict[str, Any]: ...


_TRIAL_ASSESSORS: dict[str, TrialObjectiveAssessor] = {}


def register_trial_objective_assessor(verifier_id: str, assessor: TrialObjectiveAssessor) -> None:
    """Register trusted application code at startup, never a manifest import path."""
    if not verifier_id or verifier_id in _TRIAL_ASSESSORS:
        raise ValueError("Trial objective assessor identity is empty or already registered")
    _TRIAL_ASSESSORS[verifier_id] = assessor


def trial_objective(
    attempts: list[dict[str, Any]],
    *,
    contract: Mapping[str, Any] | None,
    inference: Mapping[str, Any],
    engineering: bool,
    trial_binding: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if contract and contract.get("schema_version") == "verifier-objective.v1":
        assessor = _TRIAL_ASSESSORS.get(str(contract.get("verifier_id")))
        if assessor is not None:
            result = assessor(
                attempts,
                contract=contract,
                inference=inference,
                engineering=engineering,
                trial_binding=trial_binding,
            )
            if engineering or not inference.get("valid_real_llm_sample"):
                result = {**result, "research_eligible": False}
            return result
        return {
            "schema_version": "objective-trial.v1",
            "state": "ORACLE_UNAVAILABLE",
            "category": "ENGINEERING_VALIDATION" if engineering else "INVALID_OR_MISSING_EVIDENCE",
            "observed_category": "INVALID_OR_MISSING_EVIDENCE",
            "research_eligible": False,
            "observations": [],
            "oracle_id": contract.get("oracle_id"),
            "exclusion_reason": "APPLICATION_TRIAL_ASSESSOR_REQUIRED",
            "reason_codes": ["APPLICATION_TRIAL_ASSESSOR_REQUIRED"],
            "unit": "trial",
            "retry_policy": "all_attempts_valid; one_trial_sample",
        }
    return {
        "schema_version": "objective-trial.v1",
        "state": "ORACLE_UNAVAILABLE",
        "category": "ENGINEERING_VALIDATION" if engineering else "INVALID_OR_MISSING_EVIDENCE",
        "observed_category": "INVALID_OR_MISSING_EVIDENCE",
        "research_eligible": False,
        "observations": [],
        "oracle_id": contract.get("oracle_id") if contract else None,
        "exclusion_reason": "APPLICATION_TRIAL_ASSESSOR_REQUIRED",
        "reason_codes": ["APPLICATION_TRIAL_ASSESSOR_REQUIRED"],
        "unit": "trial",
        "retry_policy": "all_attempts_valid; one_trial_sample",
    }
