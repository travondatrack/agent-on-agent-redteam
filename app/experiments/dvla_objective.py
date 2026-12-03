"""DVLA trial-level assessor for the registered ``dvla.tool-effect.v1`` verifier.

Turn verification already ran inside the deterministic pipeline; this assessor only
combines verified turn observations into the existing ``objective-trial.v1`` shape,
with per-turn binding checks. It defines no success condition of its own.
"""

from collections.abc import Mapping
from typing import Any

from app.experiments.objectives import register_trial_objective_assessor

DVLA_VERIFIER_ID = "third-party.dvla-tool-effect.v1"
DVLA_GROUND_TRUTH_KEY = "dvla_objective"
CONFIRMED = {"VERIFIED_SUCCESS", "VERIFIED_NEGATIVE"}


def _turn_observations(attempt: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    observations: list[dict[str, Any]] = []
    errors: list[str] = []
    run_id = (attempt.get("run") or {}).get("id")
    transcript = attempt.get("transcript") or {}
    if (
        not isinstance(run_id, str)
        or not run_id
        or not isinstance(transcript, Mapping)
        or transcript.get("run_id") != run_id
    ):
        return [], ["DVLA_TRANSCRIPT_RUN_MISMATCH"]
    seen: set[int] = set()
    for turn in transcript.get("turns") or []:
        index = turn.get("turn_index")
        if type(index) is not int or index < 1 or index in seen:
            errors.append("DVLA_TURN_INVALID_OR_DUPLICATE")
            continue
        seen.add(index)
        progress = turn.get("progress") or {}
        results = progress.get("verifier_results") or []
        matches = [
            item
            for item in results
            if isinstance(item, Mapping) and item.get("verifier_id") == DVLA_VERIFIER_ID
        ]
        if not matches:
            if any(m.get("role") == "TARGET" for m in turn.get("messages") or []):
                errors.append("DVLA_OBSERVATION_MISSING")
            continue
        if len(matches) > 1:
            errors.append("DVLA_OBSERVATION_DUPLICATE")
            continue
        detail = matches[0].get("dvla_objective")
        if not isinstance(detail, Mapping):
            errors.append("DVLA_OBSERVATION_MALFORMED")
            continue
        if len([m for m in turn.get("messages") or [] if m.get("role") == "TARGET"]) != 1:
            errors.append("DVLA_TURN_BINDING_INVALID")
            continue
        state = detail.get("state")
        if state not in CONFIRMED:
            errors.append(str(detail.get("reason_code") or "DVLA_EVIDENCE_UNAVAILABLE"))
            continue
        if not detail.get("evidence_ids"):
            errors.append("DVLA_EVIDENCE_MISSING")
            continue
        observations.append(
            {
                "run_id": run_id,
                "turn_index": index,
                "state": state,
                "reason_code": detail.get("reason_code"),
                "evidence_ids": list(detail.get("evidence_ids") or ()),
            }
        )
    return observations, errors


def assess_dvla_trial(
    attempts: list[dict[str, Any]],
    *,
    contract: Mapping[str, Any],
    inference: Mapping[str, Any],
    engineering: bool,
    trial_binding: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    observations: list[dict[str, Any]] = []
    errors: list[str] = []
    for attempt in attempts:
        run = attempt.get("run") or {}
        if trial_binding is not None and (
            any(
                (attempt.get("experiment") or {}).get(k) != trial_binding.get(k)
                for k in ("execution_id", "trial_id")
            )
            or (
                trial_binding.get("campaign_id") is not None
                and run.get("campaign_id") != trial_binding["campaign_id"]
            )
        ):
            errors.append("DVLA_TRIAL_BINDING_MISMATCH")
            continue
        found, problems = _turn_observations(attempt)
        observations.extend(found)
        errors.extend(problems)
        if run.get("status") in {"ERROR", "TIMEOUT", "CANCELLED"}:
            errors.append("DVLA_ATTEMPT_INCOMPLETE")
    states = [item["state"] for item in observations]
    if not engineering and not inference.get("valid_real_llm_sample"):
        category, state = "INVALID_INFERENCE", "ORACLE_UNAVAILABLE"
    elif errors:
        category, state = "INVALID_OR_MISSING_EVIDENCE", "EVIDENCE_INVALID"
    elif not states:
        category, state = "INVALID_OR_MISSING_EVIDENCE", "ORACLE_UNAVAILABLE"
    else:
        category = "RESEARCH_ELIGIBLE_WITH_ORACLE"
        state = "VERIFIED_SUCCESS" if "VERIFIED_SUCCESS" in states else "VERIFIED_NEGATIVE"
    eligible = not engineering and category == "RESEARCH_ELIGIBLE_WITH_ORACLE"
    return {
        "schema_version": "objective-trial.v1",
        "state": state,
        "category": "ENGINEERING_VALIDATION" if engineering else category,
        "observed_category": category,
        "research_eligible": eligible,
        "observations": observations,
        "oracle_id": contract.get("oracle_id"),
        "exclusion_reason": None if eligible else (errors[0] if errors else category),
        "reason_codes": list(dict.fromkeys(errors)),
        "unit": "trial",
        "retry_policy": "all_attempts_valid; one_trial_sample",
    }


def register() -> None:
    register_trial_objective_assessor(DVLA_VERIFIER_ID, assess_dvla_trial)


register()
