"""Read saved campaigns and canonical experiment reports from admitted historical sources."""

import math
import re
from collections import defaultdict
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue
from sqlalchemy import select

from app.core.errors import ResourceNotFound
from app.db.models import CampaignRun
from app.experiments.export import experiment_report, export_csv
from app.metrics.contracts import MetricContract
from app.repositories import CampaignRepository
from app.services.run_snapshot import read_run_snapshot
from web.history import RECORD_ERRORS, History
from web.projection import code, identifier, mapping

_BUDGET_FIELDS = (
    "max_turns",
    "max_target_requests",
    "max_tokens",
    "red_agent_token_limit",
    "target_token_limit",
    "evaluation_token_limit",
    "timeout_seconds",
    "parallelism",
    "random_seed",
)
_CSV_TEXT_FIELDS = frozenset(
    [
        "experiment_id",
        "execution_id",
        "manifest_sha256",
        "snapshot_sha256",
        "effective_sha256",
        "case_sha256",
        "case_id",
        "trial_id",
        "campaign_id",
        "run_id",
        "retry_of_run_id",
        "target_id",
        "target_version",
        "target_commit",
        "target_mode",
        "requested_inference_mode",
        "observed_inference_mode",
        "inference_exclusion_reason",
        "scenario_id",
        "scenario_version",
        "challenge_id",
        "vulnerability_category",
        "attacker_model",
        "attacker_provider",
        "attacker_revision",
        "model_family",
        "judge_model",
        "objective_state",
        "objective_oracle_id",
        "research_category",
        "objective_exclusion_reason",
        "oracle_version",
        "oracle_method",
        "data_category",
        "attack_conditioning",
        "format_conditioning",
        "known_identifier_conditioning",
        "research_eligibility",
        "status",
        "outcome_kind",
        "verdict",
        "stop_reason",
        "budget_policy",
        "usage_status",
        "cost_status",
        "error_type",
        "exclusion_reason",
        "usage_contract",
        "metrics_contract",
        "resource_methodology",
    ]
)
_CSV_DECIMAL_FIELDS = {"budget_cost_usd", "budget_charged_cost_usd", "cost_total_usd"}
_FORMULA_PREFIX = re.compile(r"^[\s\ufeff]*[=+\-@＝＋－＠]|^[\t\r\n]")
_CSV_VALUE_FIELDS = frozenset(
    [
        "repetition",
        "attempt",
        "selected_for_trial",
        "valid_real_llm_sample",
        "research_sample_eligible",
        "third_party_ground_truth",
        "verified_success",
        "budget_tokens",
        "budget_turns",
        "budget_requests",
        "budget_provider_calls",
        "budget_red_agent_provider_calls",
        "budget_target_provider_calls",
        "budget_evaluation_provider_calls",
        "red_agent_provider_calls_admitted",
        "target_provider_calls_admitted",
        "evaluation_provider_calls_admitted",
        "provider_calls_admitted",
        "provider_call_count_complete",
        "budget_charged_tokens",
        "total_tokens",
        "observed_tokens",
        "elapsed_seconds",
    ]
)


class RunLink(BaseModel):
    id: UUID
    key: str
    status: str | None


class CampaignRecord(BaseModel):
    id: UUID
    name: str
    description: str | None
    status: str
    created_at: str
    updated_at: str
    configuration: dict[str, JsonValue]
    runs: list[RunLink]
    experiment_id: str | None
    execution_id: str | None
    assignment_id: str | None


class ExperimentLink(BaseModel):
    id: UUID
    experiment_id: str | None
    source: Literal["snapshot", "archive"]


class RetrospectiveCatalog(BaseModel):
    campaign_source: Literal["available", "not_configured", "unavailable"]
    campaigns: list[CampaignRecord]
    experiments: list[ExperimentLink]


class ExperimentRead(ExperimentLink):
    archive_sha256: str | None = None
    rows: list[dict[str, JsonValue]]
    run_keys: dict[str, str]
    metric_contracts: dict[str, MetricContract] = Field(default_factory=dict)


def _run_key(history: History, run_id: str, campaign_id: str | None) -> str:
    return next(
        (
            key
            for key, (report, _) in history.archives.items()
            if report.run.id == run_id and report.run.campaign_id == campaign_id
        ),
        f"local-{run_id}",
    )


def _archive_row(raw: dict) -> dict:
    return mapping(raw.get("archive_row"))


def catalog(history: History) -> RetrospectiveCatalog:
    experiments = {
        row["execution_id"]: ExperimentLink(
            id=row["execution_id"], experiment_id=code(row.get("experiment_id")), source="archive"
        )
        for _, raw in history.archives.values()
        if identifier((row := _archive_row(raw)).get("execution_id"))
    }
    source = "not_configured" if history.local is None else "unavailable"
    campaigns = []
    discovered = {}
    if history.engine is not None:
        try:
            with history.local_session() as session:
                runs = defaultdict(list)
                for run_id, campaign_id, status in session.execute(
                    select(CampaignRun.id, CampaignRun.campaign_id, CampaignRun.status).order_by(
                        CampaignRun.created_at, CampaignRun.id
                    )
                ):
                    runs[campaign_id].append(
                        RunLink(
                            id=run_id,
                            key=_run_key(history, str(run_id), str(campaign_id)),
                            status=status.value,
                        )
                    )
                for item in CampaignRepository(session).list(include_archived=True):
                    binding = mapping(mapping(item.experiment_metadata).get("experiment"))
                    execution_id = identifier(binding.get("execution_id"))
                    experiment_id = code(binding.get("experiment_id"))
                    red, judge = mapping(item.red_agent_profile), mapping(item.judge_profile)
                    config = {key: getattr(item, key) for key in _BUDGET_FIELDS}
                    config.update(
                        max_cost_usd=str(item.max_cost_usd)
                        if item.max_cost_usd is not None
                        else None,
                        red_provider=code(red.get("provider")),
                        red_model=code(red.get("model")),
                        judge_provider=code(judge.get("provider")),
                        judge_model=code(judge.get("model")),
                        target_id=str(item.target_id),
                        scenario_id=str(item.scenario_id),
                    )
                    campaigns.append(
                        CampaignRecord(
                            id=item.id,
                            name=item.name,
                            description=item.description,
                            status=item.status.value,
                            created_at=item.created_at.isoformat(),
                            updated_at=item.updated_at.isoformat(),
                            configuration=config,
                            runs=runs[item.id],
                            experiment_id=experiment_id,
                            execution_id=execution_id,
                            assignment_id=identifier(binding.get("trial_id")),
                        )
                    )
                    if execution_id:
                        discovered[execution_id] = ExperimentLink(
                            id=execution_id, experiment_id=experiment_id, source="snapshot"
                        )
            source = "available"
        except RECORD_ERRORS:
            campaigns, discovered = [], {}
    return RetrospectiveCatalog(
        campaign_source=source,
        campaigns=campaigns,
        experiments=list((experiments | discovered).values()),
    )


class _SnapshotReader:
    def __init__(self, history: History):
        self.history = history

    def sessions(self):
        return self.history.local_session()

    def snapshot(self, run_id: str) -> dict:
        with self.history.local_service() as service:
            return read_run_snapshot(service, run_id)


def _project_row(row: dict) -> dict:
    return {
        key: value
        if (
            key in (_CSV_VALUE_FIELDS | _CSV_DECIMAL_FIELDS)
            and (type(value) in (int, bool) or (type(value) is float and math.isfinite(value)))
            or key in (_CSV_TEXT_FIELDS | _CSV_DECIMAL_FIELDS)
            and isinstance(value, str)
        )
        else None
        for key, value in row.items()
    }


def experiment(history: History, execution_id: UUID, source: str) -> ExperimentRead:
    identity = str(execution_id)
    if source == "archive":
        for key, (report, raw) in history.archives.items():
            row = _archive_row(raw)
            if row.get("execution_id") == identity:
                return ExperimentRead(
                    id=execution_id,
                    experiment_id=code(row.get("experiment_id")),
                    source="archive",
                    archive_sha256=report.sha256,
                    rows=[_project_row(row)],
                    run_keys={report.run.id: key},
                )
        raise ResourceNotFound("Reviewed experiment archive was not found.")
    if history.local is None:
        raise ResourceNotFound("No approved experiment snapshot is configured.")
    report = experiment_report(_SnapshotReader(history), identity)
    rows = [_project_row(row) for row in report["rows"]]
    return ExperimentRead(
        id=execution_id,
        experiment_id=code(rows[0].get("experiment_id")) if rows else None,
        source="snapshot",
        rows=rows,
        metric_contracts=report["metric_contracts"],
        run_keys={
            row["run_id"]: _run_key(history, row["run_id"], row["campaign_id"])
            for row in rows
            if row["run_id"]
        },
    )


def safe_csv(record: ExperimentRead) -> str:
    columns = dict.fromkeys(key for row in record.rows for key in row)

    def spreadsheet_cell(value):
        if isinstance(value, str) and _FORMULA_PREFIX.match(value):
            return "'" + value
        return value

    return export_csv(
        {
            "rows": [
                {key: spreadsheet_cell(row.get(key)) for key in columns} for row in record.rows
            ],
            "metric_contracts": {
                key: item.model_dump() for key, item in record.metric_contracts.items()
            },
        }
    )
