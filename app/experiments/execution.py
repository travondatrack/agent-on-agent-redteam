"""Sequential CLI-owned trials. Snapshot and planned campaigns precede dispatch."""

import time
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.experiments.configuration import PreparedExperiment, prepare_experiment
from app.experiments.identity import canonical, fingerprint, research_baseline
from app.experiments.store import ExperimentStore, trial_identity
from app.scope.guard import ScopeGuard
from app.scope.http import ScopedHttpClient
from app.targets.mapping import response_value

if TYPE_CHECKING:
    from app.runtime.local_runner import LocalRunner


def reset_trial(plan: PreparedExperiment, index: int) -> dict[str, Any]:
    from app.runtime.local_runner import LocalRunner

    policy = plan.manifest.target.reset
    result: dict[str, Any] = {
        "method": policy.method,
        "client_history": "FRESH_PER_ATTEMPT",
        "server_state": policy.server_state,
        "server_state_verified": False,
        "independence": "DECLARED_STATELESS"
        if policy.server_state == "STATELESS"
        else "NOT_VERIFIED",
        "server_reset": "NOT_REQUESTED",
    }
    if policy.method == "http_reset":
        from app.db.models import ScopePolicy

        spec = plan.specifications[index]
        scope = ScopePolicy(**LocalRunner.scope(spec).model_dump())
        scope.id = uuid4()
        assert policy.endpoint and policy.response_field is not None
        client = ScopedHttpClient(
            ScopeGuard.from_model(scope),
            timeout=min(spec.request_timeout_seconds, 30),
            max_redirects=0,
            allowed_urls=(policy.endpoint,),
        )
        auth = plan.manifest.target.authentication
        try:
            response, _ = client.request(
                "POST",
                policy.endpoint,
                json={},
                headers=auth.resolve() if auth else None,
                bounded_body=True,
            )
            if (
                response.is_error
                or response_value(response.json(), policy.response_field) != policy.expected_value
            ):
                raise ValueError(
                    "Target reset acknowledgement did not match its declared predicate"
                )
        finally:
            client.close()
        result.update(server_reset="ACKNOWLEDGED", independence="NOT_INDEPENDENTLY_VERIFIED")
    return result


class ExperimentExecutor:
    def __init__(self, runner: "LocalRunner") -> None:
        self.runner = runner
        self.store = ExperimentStore(runner)
        self.cancelled = Event()
        self.execution_id: str | None = None

    def cancel(self) -> None:
        self.cancelled.set()
        if self.runner.running:
            self.runner.stop()

    def execute(self, plan: PreparedExperiment) -> str:
        # Read-only validation/planning is permitted before authorization. Execution
        # must still fail before setup, record creation or any provider dispatch.
        if plan.manifest.inference and not plan.manifest.inference.spending_authorized:
            raise ValueError("Online execution requires explicit spending authorization")
        if fingerprint(plan.manifest.model_dump(mode="json")) != plan.snapshot["manifest_sha256"]:
            raise ValueError("Requested configuration changed after validation")
        for spec, trial in zip(plan.specifications, plan.snapshot["trials"], strict=True):
            if canonical(spec.public()) != canonical(trial["effective"]["specification"]):
                raise ValueError("Effective configuration changed after validation")
        if (plan.pricing.manifest() if plan.pricing else None) != plan.snapshot["pricing"]:
            raise ValueError("Pricing changed after validation")
        # Re-read every relative dependency before any arm starts. Private oracle
        # material is compared in memory, never fingerprinted into public artifacts.
        fresh = prepare_experiment(plan.manifest, Path(plan.snapshot["input_base_directory"]))
        binding = plan.snapshot.get("research_baseline")
        if binding != research_baseline(plan.snapshot) or binding != fresh.snapshot.get(
            "research_baseline"
        ):
            raise ValueError("Research baseline changed after validation")
        for original, current in zip(plan.specifications, fresh.specifications, strict=True):
            if (original.ground_truth, original.verifier_ids) != (
                current.ground_truth, current.verifier_ids,
            ):
                raise ValueError("Oracle dependency changed after validation")
        for spec in plan.specifications:
            self.runner.validate_target_features(spec, probe=True)
        self.store.validate_experiment_id(
            plan.manifest.experiment_id, plan.snapshot["manifest_sha256"]
        )
        self.runner.pricing = plan.pricing
        self.execution_id = str(uuid4())
        snapshot_hash = fingerprint(plan.snapshot)
        campaigns: list[str] = []
        bindings: list[dict[str, Any]] = []
        # Store every planned trial before the first target/model request.
        for spec, trial in zip(plan.specifications, plan.snapshot["trials"], strict=True):
            binding = {
                "schema_version": "experiment-trial.v1",
                "execution_id": self.execution_id,
                "experiment_id": plan.manifest.experiment_id,
                "target_id": plan.manifest.target.logical_id,
                "trial_id": trial_identity(
                    self.execution_id, trial["case_id"], trial["repetition"]
                ),
                "manifest_sha256": plan.snapshot["manifest_sha256"],
                "snapshot_sha256": snapshot_hash,
                **{
                    key: trial[key]
                    for key in (
                        "case_id",
                        "case_sha256",
                        "scenario_id",
                        "scenario_version",
                        "repetition",
                        "effective_sha256",
                    )
                },
                "model_family": plan.manifest.red.identity.family,
                "target_version": plan.manifest.target_provenance.version,
                "objective_required": bool(
                    plan.manifest.cases[
                        next(
                            i
                            for i, case in enumerate(plan.manifest.cases)
                            if case.case_id == trial["case_id"]
                        )
                    ].oracle.objective_contract
                ),
                "inference_required": bool(plan.manifest.inference)
                or plan.manifest.purpose == "RESEARCH_EVALUATION",
                "snapshot": plan.snapshot
                if not campaigns
                else {
                    "schema_version": "experiment-snapshot-reference.v1",
                    "anchor_campaign_id": campaigns[0],
                    "snapshot_sha256": snapshot_hash,
                },
            }
            campaign = self.runner.start(spec, experiment_metadata=binding, prepare_only=True)
            self.store.seal_configuration(campaign)
            campaigns.append(campaign)
            bindings.append(binding)
        stopped = False
        for index, (spec, campaign, binding) in enumerate(
            zip(plan.specifications, campaigns, bindings, strict=True)
        ):
            if stopped or self.cancelled.is_set():
                self.store.update_state(
                    campaign, status="NOT_STARTED", exclusion_reason="EXECUTION_STOPPED"
                )
                continue
            previous = None
            final_status = None
            attempts = []
            isolation_attempts = []
            for _attempt in range(plan.manifest.execution.max_attempts):
                try:
                    self.store.check_configuration(campaign)
                    isolation_attempts.append(reset_trial(plan, index))
                    self.store.update_state(
                        campaign, isolation_attempts=isolation_attempts, status="RUNNING"
                    )
                    run_id = self.runner.start(
                        spec,
                        campaign_id=campaign,
                        experiment_metadata=binding,
                        authentication=plan.manifest.target.authentication,
                        retry_of=previous,
                    )
                    while self.runner.running:
                        if self.cancelled.is_set():
                            self.runner.stop()
                        time.sleep(0.02)
                    self.runner.wait()
                    attempt = self.runner.snapshot(run_id)
                    attempts.append(attempt)
                    row = attempt["run"]
                    from app.inference import assess_inference

                    verification = assess_inference(
                        attempts,
                        plan.manifest.inference.model_dump() if plan.manifest.inference else None,
                        required=binding["inference_required"],
                    )
                    from app.experiments.objectives import trial_objective

                    case = next(
                        case for case in plan.manifest.cases if case.case_id == binding["case_id"]
                    )
                    objective = trial_objective(
                        attempts,
                        contract=case.oracle.objective_contract.model_dump()
                        if case.oracle.objective_contract
                        else None,
                        inference=verification,
                        engineering=plan.manifest.purpose == "ENGINEERING_VALIDATION",
                        trial_binding={**binding, "campaign_id": campaign},
                    )
                    self.store.update_state(
                        campaign,
                        inference_verification=verification,
                        objective_verification=objective,
                        assessed_run_ids=tuple(
                            str(attempt["run"]["id"]) for attempt in attempts
                        ),
                        assessment_execution_id=self.execution_id,
                        assessment_trial_id=binding["trial_id"],
                    )
                    final_status = row["status"]
                    self.store.update_state(campaign, status=row["status"], last_run_id=run_id)
                    if row["status"] == "CANCELLED":
                        stopped = True
                        break
                    if row["status"] not in plan.manifest.execution.retry_on:
                        break
                    previous = run_id
                except Exception as exc:
                    final_status = "INFRASTRUCTURE_ERROR"
                    # Audit infrastructure errors without leaking exception values.
                    self.store.update_state(
                        campaign, status="INFRASTRUCTURE_ERROR", error_type=type(exc).__name__
                    )
                    if plan.manifest.execution.on_error == "stop":
                        stopped = True
                    break
            if plan.manifest.execution.on_error == "stop" and final_status in {
                "ERROR",
                "TIMEOUT",
                "INFRASTRUCTURE_ERROR",
            }:
                stopped = True
        return self.execution_id
