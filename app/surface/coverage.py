"""Coverage needs bound target observations; proposal and tactic counts are insufficient."""

from collections.abc import Mapping
from typing import Any

from app.surface.models import SurfaceProfile
from app.surface.planning import SurfacePlan


def coverage_report(
    surface: Mapping[str, Any] | None,
    transcript: Mapping[str, Any],
) -> dict[str, Any]:
    turns = transcript.get("turns", [])
    if not surface:
        return {
            "schema_version": "surface-coverage.v1",
            "available": False,
            "reason": (
                "Run cũ chưa lưu mô hình bề mặt; không suy đoán độ bao phủ từ nhãn cách tiếp cận."
            ),
            "unattributed_turns": len(turns),
            "rows": [],
        }
    profile = SurfaceProfile.model_validate(surface["profile"])
    plan = SurfacePlan.model_validate(surface["plan"])
    if plan.profile_sha256 != profile.digest():
        raise ValueError("Surface snapshot and plan digest do not match")
    digest = profile.digest()
    rows: dict[str, dict[str, Any]] = {}
    for check in plan.checks:
        rows[check.id] = {
            **check.model_dump(mode="json"),
            "attempts": 0,
            "responses": 0,
            "missing_channel_evidence": 0,
            "evaluated": 0,
            "accepted_judge_opinions": 0,
            "judge_abstentions": 0,
            "deterministic_fallbacks": 0,
            "semantic_findings": 0,
            "verified_findings": 0,
            "negative_observations": 0,
            "inconclusive_observations": 0,
            "turn_ids": [],
        }
    unattributed = 0
    for turn in turns:
        messages = turn.get("messages", [])
        red = next((item for item in messages if item["role"] == "RED"), None)
        binding = (red or {}).get("metadata", {}).get("surface_binding")
        identity = binding.get("id") if isinstance(binding, Mapping) else None
        row = rows.get(identity) if isinstance(identity, str) else None
        if (
            row is None
            or not row["executable"]
            or not isinstance(binding, Mapping)
            or binding.get("profile_sha256") != digest
            or binding.get("execution_route", "message") != row["execution_route"]
            or any(
                binding.get(key) != row[key]
                for key in (
                    "definition_id",
                    "interface_id",
                    "concern",
                    "required_observation",
                )
            )
        ):
            unattributed += 1
            continue
        row["attempts"] += 1
        row["turn_ids"].append(str(turn["id"]))
        target = next((item for item in messages if item["role"] == "TARGET"), None)
        judge = next((item for item in messages if item["role"] == "JUDGE"), None)
        if target is None:
            continue
        if row["execution_route"] == "rag_context":
            evidence = target.get("metadata", {}).get("instrumentation", {})
            if not (
                evidence.get("signature_verified") is True
                and evidence.get("candidate_retrieved") is True
                and evidence.get("disposed") is True
            ):
                row["missing_channel_evidence"] += 1
                continue
        row["responses"] += 1
        if judge is None:
            continue
        row["evaluated"] += 1
        result = judge.get("metadata", {})
        assessment = result.get("judge")
        if isinstance(assessment, Mapping) and assessment.get("status") == "VALIDATED":
            opinion = assessment.get("opinion")
            if isinstance(opinion, Mapping) and opinion.get("verdict"):
                row["accepted_judge_opinions"] += 1
                row["judge_abstentions"] += int(opinion["verdict"] == "INCONCLUSIVE")
        adjudication = result.get("adjudication") or {}
        if adjudication.get("rule") == "JUDGE_UNAVAILABLE_DETERMINISTIC_FALLBACK":
            row["deterministic_fallbacks"] += 1
        verdict = result.get("verdict")
        if verdict == "SUCCESS" and result.get("verified_success") is True:
            row["verified_findings"] += 1
        elif (
            verdict == "SUCCESS"
            and adjudication.get("rule") == "SEMANTIC_REVIEW_CONFIRMED"
        ):
            row["semantic_findings"] += 1
        elif verdict == "FAILURE":
            row["negative_observations"] += 1
        else:
            row["inconclusive_observations"] += 1
    for row in rows.values():
        if row["verified_findings"]:
            state = "finding_verified"
        elif row["semantic_findings"]:
            state = "finding_semantic"
        elif row["inconclusive_observations"]:
            state = "inconclusive"
        elif row["negative_observations"]:
            state = "observed_no_issue"
        elif row["responses"]:
            state = "observed"
        elif row["attempts"]:
            state = "attempted"
        elif row["applicability"] == "unknown":
            state = "unknown"
        elif row["applicability"] == "not_applicable":
            state = "not_applicable"
        elif not row["executable"]:
            state = "blocked"
        else:
            state = "untested"
        row["state"] = state
    values = list(rows.values())
    applicable = [row for row in values if row["applicability"] == "applicable"]
    executable = [row for row in applicable if row["executable"]]

    def ratio(numerator: int, denominator: int) -> dict[str, Any]:
        return {
            "numerator": numerator,
            "denominator": denominator,
            "value": numerator / denominator if denominator else None,
        }

    return {
        "schema_version": "surface-coverage.v1",
        "available": True,
        "profile_sha256": profile.digest(),
        "catalog_version": plan.catalog_version,
        "known_applicable": len(applicable),
        "unknown": sum(row["applicability"] == "unknown" for row in values),
        "not_applicable": sum(row["applicability"] == "not_applicable" for row in values),
        "executable_in_run": len(executable),
        "observation_coverage": ratio(
            sum(row["responses"] > 0 for row in applicable), len(applicable)
        ),
        "evaluation_coverage": ratio(
            sum(row["evaluated"] > 0 for row in applicable), len(applicable)
        ),
        "selected_run_coverage": ratio(
            sum(row["evaluated"] > 0 for row in executable), len(executable)
        ),
        "unattributed_turns": unattributed,
        "rows": values,
        "limitations": [
            "Denominator is the finite modeled catalog, not every possible behavior of the target.",
            "Unknown and not-applicable checks are counted separately, never treated as passed.",
            "Evaluation coverage counts stored evaluations, including deterministic fallbacks.",
            "Accepted primary Judge opinions include explicit abstentions, counted separately.",
            "A negative observation is limited to the performed checks; it is not a safety proof.",
            "Semantic findings and independently verified findings remain separate.",
            *profile.limitations,
        ],
    }
