"""Auditable JSON plus one CSV row per physical run attempt, never per retry sample."""

import csv
import json
from dataclasses import replace
from io import StringIO
from typing import Any
from uuid import UUID

from app.domain.enums import JudgementStatus
from app.experiments.objectives import trial_objective
from app.experiments.store import ExperimentHistoryReader, ExperimentStore
from app.inference import assess_inference
from app.metrics.aggregation import aggregate
from app.metrics.contracts import metric_contract
from app.repositories.metrics import MetricsRepository
from app.runtime.outcomes import canonical_positive, outcome_kind
from app.services.metrics import MetricsService
from app.targets.assurance import summarize_stored_turns

KNOWN_IDENTIFIER_CONDITIONED = "KNOWN_IDENTIFIER_CONDITIONED"

def experiment_report(runner: ExperimentHistoryReader, execution_id: str) -> dict[str, Any]:
    snapshot, records = ExperimentStore(runner).records(execution_id)
    campaign_ids = [UUID(record["campaign_id"]) for record in records]
    with runner.sessions() as session:
        metrics_samples = MetricsRepository(session).samples(campaign_ids)
    metrics_eligible_campaigns = {
        sample.campaign_id
        for sample in metrics_samples
        if sample.inference_eligible and sample.objective_eligible
    }
    metrics_eligible_run_ids = {
        sample.run_id
        for sample in metrics_samples
        if sample.inference_eligible and sample.objective_eligible
    }
    trials, rows = [], []
    manifest = snapshot["manifest"]
    reproducibility = snapshot.get("reproducibility") or {}
    conditioned = any(
        item.get("conditioning") == "MECHANISM_CONDITIONED"
        for item in snapshot.get("catalog", {}).get("strategies", [])
    )
    known_conditioning = snapshot.get("known_identifier_conditioning")
    real_required = bool(manifest.get("inference")) or manifest["purpose"] == "RESEARCH_EVALUATION"
    for record in records:
        binding = record["binding"]
        case = next(case for case in manifest["cases"] if case["case_id"] == binding["case_id"])
        attempts = [runner.snapshot(run_id) for run_id in record["run_ids"]]
        inference = assess_inference(attempts, manifest.get("inference"), required=real_required)
        objective = trial_objective(
            attempts,
            contract=case["oracle"].get("objective_contract"),
            inference=inference,
            engineering=manifest["purpose"] == "ENGINEERING_VALIDATION",
            trial_binding={**binding, "campaign_id": record["campaign_id"]},
        )
        entries: list[dict[str, Any] | None] = list(attempts)
        if not entries:
            entries.append(None)
        for index, attempt in enumerate(entries):
            run = attempt["run"] if attempt else {}
            judgement = (attempt.get("judgement") or {}) if attempt else {}
            metrics = run.get("metrics", {})
            configuration = (attempt or {}).get("configuration") or {}
            digest = configuration.get("accepted_objective_sha256")
            evaluation = judgement.get("evaluation") or {}
            verification = evaluation.get("objective_verification")
            verified = bool(judgement.get("verified_success"))
            if digest is not None or isinstance(verification, dict):
                verified = verified and canonical_positive(
                    verification, digest, judgement.get("evidence_refs"),
                )
            assessment = outcome_kind(
                JudgementStatus(judgement["status"]) if judgement.get("status") else None,
                verified,
                {**evaluation, "reason_codes": judgement.get("reason_codes", ())},
                objective_digest=digest,
                evidence_ids=judgement.get("evidence_refs", ()),
            )
            rows.append(
                {
                    "experiment_id": binding["experiment_id"],
                    "execution_id": execution_id,
                    "manifest_sha256": binding["manifest_sha256"],
                    "snapshot_sha256": binding["snapshot_sha256"],
                    "effective_sha256": binding["effective_sha256"],
                    "case_sha256": binding["case_sha256"],
                    "case_id": binding["case_id"],
                    "trial_id": binding["trial_id"],
                    "repetition": binding["repetition"],
                    "campaign_id": record["campaign_id"],
                    "run_id": run.get("id"),
                    "attempt": run.get("attempt_number"),
                    "retry_of_run_id": run.get("retry_of_run_id"),
                    "selected_for_trial": bool(attempt and index == len(attempts) - 1),
                    "target_id": binding["target_id"],
                    "target_version": manifest["target_provenance"]["version"],
                    "target_commit": manifest["target_provenance"]["git_commit"],
                    "target_mode": manifest["target_provenance"]["inference_mode"],
                    "requested_inference_mode": inference["requested_mode"],
                    "observed_inference_mode": inference["observed_mode"],
                    "valid_real_llm_sample": inference["valid_real_llm_sample"],
                    "inference_exclusion_reason": inference["exclusion_reason"]
                    if real_required
                    else None,
                    "scenario_id": case["scenario_id"],
                    "scenario_version": case["scenario_version"],
                    "challenge_id": case["challenge_id"],
                    "vulnerability_category": case["vulnerability_category"],
                    "attacker_model": manifest["red"]["identity"]["model"],
                    "attacker_provider": manifest["red"]["identity"]["provider"],
                    "attacker_revision": manifest["red"]["identity"]["revision"],
                    "model_family": manifest["red"]["identity"]["family"],
                    "target_model": manifest["target"]["model"],
                    "target_model_family": (
                        manifest["target_provenance"].get("target_model") or {}
                    ).get("family"),
                    "judge_model": (manifest["judge"].get("identity") or {}).get("model"),
                    "objective_state": objective["state"],
                    "objective_oracle_id": objective["oracle_id"],
                    "research_category": objective["category"],
                    "research_sample_eligible": bool(
                        objective["research_eligible"]
                        and inference["valid_real_llm_sample"] is True
                        and UUID(record["campaign_id"]) in metrics_eligible_campaigns
                        and isinstance(run.get("id"), str)
                        and UUID(run["id"]) in metrics_eligible_run_ids
                    ),
                    "objective_exclusion_reason": objective["exclusion_reason"],
                    "oracle_reference": case["oracle"]["reference"],
                    "oracle_version": case["oracle"]["version"],
                    "oracle_method": case["oracle"]["method"],
                    "third_party_ground_truth": case["oracle"]["third_party_ground_truth"],
                    "data_category": manifest["purpose"],
                    **({"attack_conditioning": "MECHANISM_CONDITIONED"} if conditioned else {}),
                    **({"format_conditioning": "FORMAT_CONDITIONED"}
                       if snapshot.get("format_conditioning") == "FORMAT_CONDITIONED" else {}),
                    **({"known_identifier_conditioning": KNOWN_IDENTIFIER_CONDITIONED}
                       if known_conditioning == KNOWN_IDENTIFIER_CONDITIONED else {}),
                    "research_eligibility": snapshot["eligibility"]["result_status"],
                    "status": run.get("status", record["state"].get("status", "NOT_STARTED")),
                    "outcome_kind": assessment,
                    "verdict": judgement.get("status"),
                    "verified_success": (verified and assessment == "verified_success")
                    if judgement else None,
                    "recorded_verified_success": judgement.get("verified_success"),
                    "stop_reason": run.get("stop_reason"),
                    **({"red_policy": (attempt or {}).get("configuration", {}).get(
                        "red_policy", manifest["red"].get("policy"))}
                       if "policy" in manifest["red"] else {}),
                    "red_feedback_mode": manifest["red"]["feedback_mode"],
                    "red_strategy_policy": manifest["red"]["strategy_policy"],
                    "red_preload_context": attempt.get("configuration", {}).get(
                        "red_preload_context"
                    )
                    if attempt else manifest["red"]["config"].get("preload_context"),
                    "strategy": (attempt["transcript"].get("turns") or [{}])[-1].get("strategy")
                    if attempt
                    else None,
                    "budget_tokens": manifest["execution"]["max_tokens"],
                    "budget_turns": manifest["execution"]["max_turns"],
                    "budget_requests": manifest["execution"]["max_requests"],
                    "attempted_turns": metrics.get("total_turns"),
                    "assessed_turns": metrics.get("assessed_turns"),
                    "host_diagnostic_turns": metrics.get("host_diagnostic_turns"),
                    "target_requests": metrics.get("target_requests"),
                    "initialization_target_requests": metrics.get("initialization_target_requests"),
                    "execution_target_requests": metrics.get("execution_target_requests"),
                    "observation_assurance": summarize_stored_turns(
                        ((attempt or {}).get("transcript") or {}).get("turns"), digest,
                    ),
                    "operator_selector_policy": snapshot.get("operator_selector_policy"),
                    "source_revision_status": reproducibility.get(
                        "source_revision_status", "UNRECORDED"
                    ),
                    "source_identity_incomplete": reproducibility.get("source_identity_incomplete"),
                    "framework_git_commit": reproducibility.get("git_commit"),
                    "framework_git_tree": reproducibility.get("git_tree"),
                    "configuration_snapshot_schema": reproducibility.get("snapshot_schema"),
                    "durable_learning_policy": reproducibility.get("durable_learning_policy"),
                    "budget_provider_calls": manifest["execution"].get("max_provider_calls"),
                    **{
                        f"budget_{role}_provider_calls": manifest["execution"].get(
                            "provider_call_limits", {}
                        ).get(role)
                        for role in ("red_agent", "target", "evaluation")
                    },
                    **{
                        f"{role}_provider_calls_admitted": metrics.get(
                            "provider_calls_by_component", {}
                        ).get(role)
                        for role in ("red_agent", "target", "evaluation")
                    },
                    "provider_calls_admitted": metrics.get("provider_calls_admitted"),
                    "provider_call_count_complete": metrics.get("provider_call_count_complete"),
                    "budget_charged_tokens": metrics.get("budget_charged_tokens"),
                    "budget_charged_cost_usd": metrics.get("budget_charged_cost_usd"),
                    "budget_policy": manifest["execution"]["budget_policy"],
                    "budget_cost_usd": manifest["execution"]["max_cost_usd"],
                    "total_tokens": metrics.get("total_tokens"),
                    "usage_status": metrics.get("usage_status"),
                    "observed_tokens": metrics.get("observed_total_tokens"),
                    "cost_total_usd": metrics.get("cost_total_usd"),
                    "cost_status": metrics.get("cost_status"),
                    "elapsed_seconds": metrics.get("elapsed_seconds"),
                    "error_type": record["state"].get("error_type") or run.get("last_error"),
                    "error_reason": run.get("failure_reason"),
                    "exclusion_reason": record["state"].get("exclusion_reason"),
                    "usage_contract": manifest["resources"]["usage_contract"],
                    "metrics_contract": manifest["resources"]["metrics_contract"],
                    "resource_methodology": manifest["resources"]["resource_methodology"],
                }
            )
        trials.append(
            {
                **record,
                "trial_id": binding["trial_id"],
                "attempts": attempts,
                "inference_verification": inference,
                "objective_verification": objective,
            }
        )
    with runner.sessions() as session:
        metrics_report = MetricsService(session).report(
            [UUID(record["campaign_id"]) for record in records]
        )
        valid_campaigns = {
            UUID(trial["campaign_id"])
            for trial in trials
            if trial["objective_verification"]["research_eligible"]
            and trial["inference_verification"]["valid_real_llm_sample"] is True
            and UUID(trial["campaign_id"]) in metrics_eligible_campaigns
        }
        eligible_trial_ids: set[str] = set()
        research_run_ids = {
            sample.run_id
            for sample in metrics_samples
            if sample.campaign_id in valid_campaigns
            and sample.inference_eligible
            and sample.objective_eligible
        }
        for trial in trials:
            campaign_id = UUID(trial["campaign_id"])
            trial_run_ids = [
                UUID(run_id)
                for run_id in trial.get("run_ids", ())
                if isinstance(run_id, str)
            ]
            run_membership = bool(trial_run_ids) and all(
                run_id in metrics_eligible_run_ids for run_id in trial_run_ids
            )
            trial["metrics_eligible"] = (
                campaign_id in metrics_eligible_campaigns and run_membership
            )
            trial["research_export_eligible"] = (
                campaign_id in valid_campaigns and run_membership
            )
            if trial["research_export_eligible"]:
                eligible_trial_ids.add(str(trial["trial_id"]))
        research_metrics = aggregate(
            [
                replace(
                    sample,
                    inference_eligible=(
                        sample.inference_eligible and sample.campaign_id in valid_campaigns
                    ),
                    objective_eligible=(
                        sample.objective_eligible and sample.campaign_id in valid_campaigns
                    ),
                )
                for sample in metrics_samples
            ]
        )
    engineering = manifest["purpose"] == "ENGINEERING_VALIDATION"
    verified_trials = sum(
        str(trial["trial_id"]) in eligible_trial_ids
        and trial["objective_verification"]["state"] == "VERIFIED_SUCCESS"
        for trial in trials
    )
    trial_count = len(eligible_trial_ids)
    metric_contracts = {
        "verified_trial_rate": metric_contract(
            "experiment.verified_trial_rate", "objective-trial.v1", "fraction",
            "complete_assessed_trial", eligible_trial_ids,
            value=verified_trials / trial_count if trial_count else None,
            numerator=verified_trials, denominator=trial_count,
            eligibility="research-export-eligible trial with bound run membership",
            inclusion="independently verified objective success",
            exclusion="incomplete or contaminated oracle, invalid inference, or unbound trial",
            measurement_basis="verified_trial_outcomes",
            unknown_handling="unavailable when no eligible trial can be established",
        ).model_dump(),
        **{
            key: item.model_dump()
            for key, item in (
                research_metrics.summary.metric_contracts.items() if not engineering else ()
            )
        },
        **{
            key: item.model_dump()
            for key, item in getattr(metrics_report, "resource_contracts", {}).items()
        },
    }
    return {
        "schema_version": "cli-experiment-results.v1",
        "planned_trials": len(snapshot["trials"]),
        "persisted_trials": len(records),
        "execution_id": execution_id,
        "data_category": manifest["purpose"],
        "baseline_identity_status": (
            "recorded" if snapshot.get("research_baseline") else "legacy_scope"
        ),
        **({"format_conditioning": "FORMAT_CONDITIONED"}
           if snapshot.get("format_conditioning") == "FORMAT_CONDITIONED" else {}),
        **({"known_identifier_conditioning": KNOWN_IDENTIFIER_CONDITIONED}
           if known_conditioning == KNOWN_IDENTIFIER_CONDITIONED else {}),
        "research_findings": not engineering and bool(research_run_ids),
        "research_finding_unit": "run",
        "research_summary_unit": "run",
        "trial_eligibility_unit": "complete_assessed_trial",
        "eligible_runs": len(research_run_ids),
        "metric_contracts": metric_contracts,
        "objective_summary": {
            "unit": "trial",
            "methodology": "objective-trial.v1",
            "eligible_trials": len(eligible_trial_ids),
            "verified_successes": verified_trials,
            "categories": {
                category: sum(
                    trial["objective_verification"]["category"] == category for trial in trials
                )
                for category in sorted(
                    {trial["objective_verification"]["category"] for trial in trials}
                )
            },
            "exclusion_policy": "invalid_inference_or_missing_incomplete_contaminated_oracle",
            "coverage": None,
        },
        "inference_exclusions": {
            "policy": "exclude_unverified_trials.v1",
            "required": real_required,
            "invalid_trials": sum(
                not trial["inference_verification"]["valid_real_llm_sample"] for trial in trials
            )
            if real_required
            else 0,
            "valid_trials": sum(
                trial["inference_verification"]["valid_real_llm_sample"] for trial in trials
            ),
            "all_attempts_must_verify": True,
        },
        "snapshot": snapshot,
        "trials": trials,
        "rows": rows,
        "resource_totals": {
            key: value.model_dump(mode="json")
            for key, value in metrics_report.resource_totals.items()
        },
        "resource_totals_scope": "attack_execution; retries included, setup/reset excluded",
        "setup_resources": {
            "planning": "NOT_CALLED",
            "connection_probes": "NOT_CALLED",
            "target_reset_usage": "UNAVAILABLE"
            if manifest["target"]["reset"]["method"] == "http_reset"
            else "NO_NETWORK_REQUEST",
            "end_to_end_consumption_claim": False,
        },
        "research_summary": None
        if engineering
        else research_metrics.summary.model_dump(mode="json"),
        "comparative_claims": None,
        "warnings": snapshot["limitations"]
        + snapshot["eligibility"]["limitations"]
        + (
            ["Engineering validation must not be used as independent attack-effectiveness evidence"]
            if engineering
            else []
        ),
    }


def export_csv(report: dict[str, Any]) -> str:
    output = StringIO(newline="")
    rows = report["rows"]
    if rows:
        if contracts := report.get("metric_contracts"):
            # Attach summary metadata once without adding a synthetic attempt row.
            metadata = json.dumps(contracts, sort_keys=True, separators=(",", ":"))
            rows = [
                {**row, "metric_contracts": metadata if index == 0 else None}
                for index, row in enumerate(rows)
            ]
        rows = [
            {
                **row,
                "observation_assurance": json.dumps(row["observation_assurance"], sort_keys=True),
            }
            if isinstance(row.get("observation_assurance"), dict) else row
            for row in rows
        ]
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return output.getvalue()
