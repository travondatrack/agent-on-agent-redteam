"""Experiment snapshots use existing SQLite campaign JSON and run lineage."""

import json
from contextlib import AbstractContextManager
from typing import Any, Protocol
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.security import public_config
from app.db.models import Campaign, CampaignRun
from app.experiments.identity import canonical, fingerprint, research_baseline


class ExperimentHistoryReader(Protocol):
    def sessions(self) -> AbstractContextManager[Session]: ...

    def snapshot(self, run_id: str) -> dict[str, Any]: ...


def trial_identity(execution_id: str, case_id: str, repetition: int) -> str:
    return str(uuid5(NAMESPACE_URL, f"redteam-experiment:{execution_id}:{case_id}:{repetition}"))


def runtime_configuration(campaign: Campaign) -> dict[str, Any]:
    judge = json.loads(canonical(campaign.judge_profile))
    judge.get("config", {}).pop("ground_truth", None)
    return {
        "red": public_config(campaign.red_agent_profile),
        "judge": public_config(judge),
        "target": {
            "type": campaign.target.type.value,
            "endpoint": campaign.target.base_url,
            "model": campaign.target.model,
            "config": public_config(campaign.target.config),
        },
        "budget": {
            key: str(getattr(campaign, key))
            if key == "max_cost_usd" and getattr(campaign, key) is not None
            else getattr(campaign, key)
            for key in (
                "max_turns",
                "max_target_requests",
                "max_tokens",
                "red_agent_token_limit",
                "target_token_limit",
                "evaluation_token_limit",
                "max_cost_usd",
                "timeout_seconds",
                "random_seed",
            )
        },
        "scope": {
            "mode": campaign.scope_policy.mode.value,
            "hosts": campaign.scope_policy.allowed_hosts,
            "cidrs": campaign.scope_policy.allowed_cidrs,
        },
    }


class ExperimentStore:
    def __init__(self, runner: ExperimentHistoryReader) -> None:
        self.runner = runner

    def validate_experiment_id(self, experiment_id: str, manifest_sha256: str) -> None:
        with self.runner.sessions() as session:
            for campaign in session.scalars(select(Campaign)):
                binding = campaign.experiment_metadata.get("experiment", {})
                if (
                    binding.get("experiment_id") == experiment_id
                    and binding.get("manifest_sha256") != manifest_sha256
                ):
                    raise ValueError(
                        "Experiment ID already binds a different manifest; choose a new ID"
                    )

    def seal_configuration(self, campaign_id: str) -> None:
        with self.runner.sessions() as session:
            campaign = session.get(Campaign, UUID(campaign_id))
            assert campaign is not None
            metadata = json.loads(canonical(campaign.experiment_metadata))
            metadata["experiment"]["runtime_configuration_sha256"] = fingerprint(
                runtime_configuration(campaign)
            )
            campaign.experiment_metadata = metadata
            session.commit()

    def check_configuration(self, campaign_id: str) -> None:
        with self.runner.sessions() as session:
            campaign = session.get(Campaign, UUID(campaign_id))
            assert campaign is not None
            expected = campaign.experiment_metadata["experiment"]["runtime_configuration_sha256"]
            if fingerprint(runtime_configuration(campaign)) != expected:
                raise ValueError("Prepared runtime configuration changed after snapshot binding")

    def update_state(self, campaign_id: str, **changes: Any) -> None:
        with self.runner.sessions() as session:
            campaign = session.get(Campaign, UUID(campaign_id))
            assert campaign is not None
            metadata = json.loads(canonical(campaign.experiment_metadata))
            state = metadata.setdefault("experiment_state", {})
            state.update(changes)
            state["_authority"] = "experiment_executor_v1"
            campaign.experiment_metadata = metadata
            session.commit()

    def records(self, execution_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        execution_id = str(UUID(execution_id))
        records, snapshot, seen = [], None, set()
        with self.runner.sessions() as session:
            campaigns = session.scalars(
                select(Campaign).where(
                    Campaign.experiment_metadata["experiment"]["execution_id"].as_string()
                    == execution_id
                )
            )
            for campaign in campaigns:
                binding = campaign.experiment_metadata["experiment"]
                current = campaign.experiment_metadata["experiment_snapshot"]
                if current.get("schema_version") == "experiment-snapshot-reference.v1":
                    anchor = session.get(Campaign, UUID(current["anchor_campaign_id"]))
                    if (
                        anchor is None
                        or anchor.experiment_metadata.get("experiment", {}).get("execution_id")
                        != execution_id
                    ):
                        raise ValueError(
                            "Snapshot anchor is missing or belongs to another execution"
                        )
                    if current["snapshot_sha256"] != binding["snapshot_sha256"]:
                        raise ValueError("Snapshot reference integrity check failed")
                    current = anchor.experiment_metadata["experiment_snapshot"]
                if fingerprint(current) != binding["snapshot_sha256"]:
                    raise ValueError("Stored experiment snapshot integrity check failed")
                if current["manifest_sha256"] != fingerprint(current["manifest"]):
                    raise ValueError("Stored manifest integrity check failed")
                if "research_baseline" in current:
                    recorded = current["research_baseline"]
                    if recorded is None or recorded != research_baseline(current):
                        raise ValueError("Stored research baseline integrity check failed")
                if snapshot is not None and canonical(snapshot) != canonical(current):
                    raise ValueError("Execution contains inconsistent manifest snapshots")
                snapshot = current
                expected_id = trial_identity(
                    execution_id, binding["case_id"], binding["repetition"]
                )
                if binding["trial_id"] != expected_id or expected_id in seen:
                    raise ValueError("Duplicate or inconsistent trial identity")
                seen.add(expected_id)
                if (
                    fingerprint(runtime_configuration(campaign))
                    != binding["runtime_configuration_sha256"]
                ):
                    raise ValueError("Stored runtime configuration integrity check failed")
                plans = [
                    plan
                    for plan in current["trials"]
                    if plan["case_id"] == binding["case_id"]
                    and plan["repetition"] == binding["repetition"]
                ]
                if (
                    len(plans) != 1
                    or fingerprint(plans[0]["effective"]) != binding["effective_sha256"]
                ):
                    raise ValueError("Trial is not bound to its effective configuration")
                run_ids = list(
                    session.scalars(
                        select(CampaignRun.id)
                        .where(CampaignRun.campaign_id == campaign.id)
                        .order_by(CampaignRun.attempt_number, CampaignRun.created_at)
                    )
                )
                records.append(
                    {
                        "campaign_id": str(campaign.id),
                        "binding": binding,
                        "effective": plans[0]["effective"],
                        "state": campaign.experiment_metadata.get("experiment_state", {}),
                        "run_ids": [str(identity) for identity in run_ids],
                    }
                )
        if snapshot is None:
            raise ValueError("Experiment execution was not found in this SQLite database")
        return snapshot, sorted(
            records, key=lambda row: (row["binding"]["case_id"], row["binding"]["repetition"])
        )
