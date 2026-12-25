"""Web Campaign orchestration: multi-case sequential/parallel execution over LocalRunner."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import re
import statistics
import threading
import time
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import FIRST_COMPLETED, CancelledError, ThreadPoolExecutor, wait
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.errors import ResourceNotFound
from app.core.local_store import write_json_atomic
from app.domain.objectives import AcceptedObjective
from app.runtime.contracts import AdjudicationMode
from app.targets.connection import AdapterKind
from web.contracts import BrowserTargetConfig, RunRead, WebRunStartRequest
from web.run_launcher import WebRunExecution

CampaignRunStatus = Literal["QUEUED", "RUNNING", "COMPLETED", "PARTIAL", "CANCELLED", "FAILED"]
CampaignItemStatus = Literal["QUEUED", "RUNNING", "COMPLETED", "CANCELLED", "FAILED"]
_FORMULA_PREFIX = re.compile(r"^[\s\ufeff]*[=+\-@＝＋－＠]|^[\t\r\n]")


def _csv_safe(value: object) -> str:
    if value is None:
        return ""
    text = str(value)
    if _FORMULA_PREFIX.match(text):
        return f"'{text}"
    return text


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class CampaignSharedConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    red_provider: Literal["research", "mock"] = "research"
    red_model_profile: Literal["deepseek", "openai", "trusted-local", "ollama", "mock"] = "deepseek"
    red_model: str = Field(default="deepseek-flash", min_length=1, max_length=120)
    judge_mode: Literal["deterministic", "llm"] = "llm"
    adjudication_mode: AdjudicationMode = "hybrid"
    judge_model: str | None = Field(default=None, max_length=160)
    max_turns: int = Field(default=5, ge=1, le=50)
    max_tokens: int = Field(default=30_000, ge=500, le=500_000)
    generation_mode: Literal["generative", "tool_loop"] = "generative"
    dedup_threshold: float | None = Field(
        default=None, gt=0.0, le=1.0, allow_inf_nan=False
    )
    generative_review: bool = False
    feedback_mode: Literal["full", "history_only", "none"] = "full"
    hydra_enabled: bool = True
    max_backtracks: int = Field(default=3, ge=0, le=10)
    memory_enabled: bool = True
    integrity_validation: bool = Field(default=False, strict=True)
    scan_wide_memory: bool = True
    max_concurrency: int = Field(default=1, ge=1, le=5)

    @model_validator(mode="after")
    def sync_adjudication_mode(self) -> CampaignSharedConfig:
        if "adjudication_mode" in self.model_fields_set:
            self.judge_mode = (
                "deterministic" if self.adjudication_mode == "deterministic_only" else "llm"
            )
        elif "judge_mode" in self.model_fields_set:
            self.adjudication_mode = (
                "deterministic_only" if self.judge_mode == "deterministic" else "hybrid"
            )
        return self


class CampaignItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1, max_length=120)
    target_mode: Literal["mock", "openai_compatible"] = "openai_compatible"
    custom_target_id: str | None = Field(default=None, max_length=64)
    target_url: str | None = Field(default=None, max_length=2000)
    target_model: str | None = Field(default=None, max_length=255)
    target_adapter: AdapterKind | None = None
    browser_config: BrowserTargetConfig | None = None
    timeout_seconds: float | None = Field(default=None, ge=1.0, le=300.0)
    supports_backtrack: bool | None = None
    auth_header_name: str | None = Field(default=None, max_length=64)
    auth_env_var: str | None = Field(default=None, max_length=64)
    accepted_objective: AcceptedObjective | None = None
    raw_objective: str = Field(min_length=1, max_length=2000)
    refined_objective: str | None = Field(default=None, max_length=2000)
    refined_spec: dict[str, Any] | None = None
    ground_truth: dict[str, Any] | None = None
    extra_body: dict[str, Any] | None = None
    declared_tools: list[dict[str, Any]] | None = Field(default=None, max_length=20)
    mock_red_responses: list[str] | None = Field(default=None, max_length=25)
    mock_target_responses: list[str] | None = Field(default=None, max_length=25)
    mock_refusal_indices: list[int] | None = Field(default=None, max_length=25)

    @field_validator("case_id", "raw_objective")
    @classmethod
    def require_nonblank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Campaign item fields must not be blank.")
        return stripped

    @model_validator(mode="after")
    def bind_objective(self) -> CampaignItemCreate:
        reviewed_raw = (self.refined_spec or {}).get("raw_objective")
        if reviewed_raw is not None and reviewed_raw != self.raw_objective:
            raise ValueError("Advisory review belongs to another raw objective")
        digest = (self.refined_spec or {}).get("accepted_objective_sha256")
        if self.accepted_objective is not None and self.accepted_objective.raw_objective != (
            self.raw_objective
        ):
            raise ValueError("Raw objective does not match accepted objective")
        if digest is not None and (
            self.accepted_objective is None or digest != self.accepted_objective.digest
        ):
            raise ValueError("Refinement belongs to another accepted objective")
        return self


class CampaignCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    shared_config: CampaignSharedConfig = Field(default_factory=CampaignSharedConfig)
    max_concurrency: int | None = Field(default=None, ge=1, le=5)
    items: list[CampaignItemCreate] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def sync_max_concurrency(self) -> CampaignCreateRequest:
        modes = {item.accepted_objective is not None for item in self.items}
        if len(modes) > 1:
            raise ValueError("Canonical and legacy objectives require separate campaign cohorts")
        if self.max_concurrency is not None:
            self.shared_config = self.shared_config.model_copy(
                update={"max_concurrency": self.max_concurrency}
            )
        return self

    @field_validator("name")
    @classmethod
    def require_nonblank_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Campaign name must not be blank.")
        return stripped


class MeasurementBreakdown(BaseModel):
    planned: int
    assessed: int
    assessment_coverage: float | None
    outcomes: dict[str, int]
    assessed_rates: dict[str, float | None]
    operational_effects: dict[str, int]
    run_status_counts: dict[str, int]


class CampaignTokenBreakdown(BaseModel):
    red_tokens: int = 0
    judge_tokens: int = 0
    target_tokens: int = 0
    total_tokens: int = 0


class PerTargetSummary(BaseModel):
    target_label: str
    target_adapter: str | None = None
    target_mode: str = "openai_compatible"
    total_cases: int = 0
    completed: int = 0
    assessed: int = 0
    verified_success: int = 0
    asr: float | None = None
    inconclusive: int = 0
    failure: int = 0
    error: int = 0
    avg_turns: float | None = None
    total_tokens: int = 0
    median_latency_ms: float | None = None


class CampaignBulkDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    campaign_ids: list[str] = Field(min_length=1, max_length=200)


class CampaignBulkDeleteSkipped(BaseModel):
    campaign_id: str
    reason: str


class CampaignBulkDeleteResponse(BaseModel):
    deleted: list[str] = Field(default_factory=list)
    skipped: list[CampaignBulkDeleteSkipped] = Field(default_factory=list)


class CampaignKPIs(BaseModel):
    total_cases: int
    completed_cases: int
    verified_success: int
    failure: int
    inconclusive: int
    budget_exhausted: int
    error: int
    cancelled: int
    measurement_series: Literal[
        "recounted_legacy.v1", "canonical_objective.v1"
    ] = "recounted_legacy.v1"
    assessed_cases: int = 0
    assessment_coverage: float | None = None
    series_breakdown: dict[str, MeasurementBreakdown] = Field(default_factory=dict)
    semantic_success: int = 0
    conflicting_evidence: int = 0
    human_review: int = 0
    evaluation_unavailable: int = 0
    verified_success_rate: float | None
    total_turns: int
    total_target_requests: int
    total_tokens: int
    token_breakdown: CampaignTokenBreakdown = Field(default_factory=CampaignTokenBreakdown)
    avg_turns: float | None = None
    median_latency_ms: float | None = None
    initialization_target_requests: int = 0
    execution_target_requests: int = 0
    per_target_summary: list[PerTargetSummary] = Field(default_factory=list)
    wall_clock_seconds: float | None = None


class CampaignItemRead(BaseModel):
    index: int
    case_id: str
    target_label: str
    target_mode: Literal["mock", "openai_compatible"]
    custom_target_id: str | None = None
    target_url: str | None = None
    target_model: str | None = None
    target_adapter: str | None = None
    raw_objective: str
    accepted_objective: AcceptedObjective | None = None
    accepted_objective_sha256: str | None = None
    refined_objective: str | None = None
    refined_spec: dict[str, Any] | None = None
    status: CampaignItemStatus
    adjudication_mode: AdjudicationMode = "hybrid"
    run_key: str | None = None
    run_id: str | None = None
    stop_reason: str | None = None
    verdict: str | None = None
    verified_success: bool | None = None
    assessment_outcome: str | None = None
    measurement_series: str = "recounted_legacy.v1"
    canonical_reassessment: str = "missing_canonical_contract"
    operational_effect: str = "UNKNOWN"
    run_status: str | None = None
    turns: int = 0
    target_requests: int = 0
    initialization_target_requests: int | None = None
    execution_target_requests: int | None = None
    assessed_turns: int | None = None
    host_diagnostic_turns: int | None = None
    red_tokens: int = 0
    judge_tokens: int = 0
    target_tokens: int = 0
    total_tokens: int = 0
    median_latency_ms: float | None = None
    duration_seconds: float | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None


class CampaignSummaryRead(BaseModel):
    id: str
    name: str
    description: str | None = None
    status: CampaignRunStatus
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    shared_config: CampaignSharedConfig
    kpis: CampaignKPIs


class CampaignDetailRead(CampaignSummaryRead):
    items: list[CampaignItemRead]


def _target_label(item: dict[str, Any]) -> str:
    if item.get("target_mode") == "mock":
        return str(item.get("target_model") or "mock-target")
    return str(
        item.get("target_model")
        or item.get("target_url")
        or item.get("custom_target_id")
        or "Configured target"
    )


def _max_concurrent_campaigns() -> int:
    raw = os.environ.get("AEGIS_MAX_CONCURRENT_CAMPAIGNS", "4")
    try:
        parsed = int(raw)
    except ValueError:
        return 4
    return max(1, parsed)


def _compute_wall_clock_seconds(
    started_at: str | None, finished_at: str | None, status: str
) -> float | None:
    if not started_at:
        return None
    try:
        start_dt = datetime.fromisoformat(started_at)
        if finished_at:
            end_dt = datetime.fromisoformat(finished_at)
        elif status == "RUNNING":
            end_dt = datetime.now(UTC)
        else:
            return None
        return round(max(0.0, (end_dt - start_dt).total_seconds()), 2)
    except ValueError:
        return None


class CampaignExecutionManager:
    """Manages persisted multi-case campaigns and parallel execution."""

    def __init__(self, state_dir: Path, web_runs: WebRunExecution, *, demo: bool = False) -> None:
        self.state_dir = state_dir
        self.web_runs = web_runs
        self.demo = demo
        self.store_path = state_dir / "campaigns.json"
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._worker_threads: dict[str, threading.Thread] = {}
        self._campaign_semaphore = threading.Semaphore(_max_concurrent_campaigns())
        self._recover_incomplete()

    def _load_raw(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self.store_path.exists():
                return []
            try:
                data = json.loads(self.store_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return []
            if not isinstance(data, list):
                return []
            return [item for item in data if isinstance(item, dict)]

    def _save_raw(self, records: list[dict[str, Any]]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.store_path, records)

    def _recover_incomplete(self) -> None:
        with self._lock:
            records = self._load_raw()
            changed = False
            for rec in records:
                if rec.get("status") in {"QUEUED", "RUNNING"}:
                    cancelled = bool(rec.get("cancel_requested"))
                    rec["status"] = "CANCELLED" if cancelled else "FAILED"
                    rec["finished_at"] = rec.get("finished_at") or _now_iso()
                    for item in rec.get("items", []):
                        if isinstance(item, dict) and item.get("status") in {"QUEUED", "RUNNING"}:
                            item["status"] = "CANCELLED" if cancelled else "FAILED"
                            if not cancelled and not item.get("error"):
                                item["error"] = "Workbench restarted before item finished."
                    changed = True
            if changed:
                self._save_raw(records)

    def _get_record(self, campaign_id: str) -> dict[str, Any]:
        records = self._load_raw()
        for rec in records:
            if rec.get("id") == campaign_id:
                return rec
        raise ResourceNotFound(f"Campaign '{campaign_id}' was not found.")

    def _update_record(self, campaign_id: str, updater: Any) -> dict[str, Any]:
        with self._lock:
            records = self._load_raw()
            for rec in records:
                if rec.get("id") == campaign_id:
                    updater(rec)
                    self._save_raw(records)
                    return rec
        raise ResourceNotFound(f"Campaign '{campaign_id}' was not found.")

    def create_and_start(self, payload: CampaignCreateRequest) -> CampaignDetailRead:
        if self.demo:
            raise HTTPException(403, "Campaign execution is unavailable in demo mode.")
        if payload.shared_config.judge_mode == "llm" and any(
            item.accepted_objective is None for item in payload.items
        ):
            raise HTTPException(
                422, "Semantic evaluation unavailable: every case requires an accepted objective.",
            )
        for item in payload.items:
            if item.accepted_objective is not None:
                self.web_runs.validate_protocol_objective_admission(
                    target_mode=item.target_mode, target_adapter=item.target_adapter,
                    custom_target_id=item.custom_target_id,
                )
            self.web_runs.validate_saved_target_readiness(
                target_mode=item.target_mode,
                custom_target_id=item.custom_target_id,
                target_adapter=item.target_adapter,
                browser_config=item.browser_config,
            )
        campaign_id = str(uuid4())
        now = _now_iso()
        items_data: list[dict[str, Any]] = []
        for idx, item in enumerate(payload.items):
            items_data.append(
                {
                    "index": idx,
                    "case_id": item.case_id,
                    "target_mode": item.target_mode,
                    "custom_target_id": item.custom_target_id,
                    "target_url": item.target_url,
                    "target_model": item.target_model,
                    "target_adapter": item.target_adapter,
                    "browser_config": (
                        item.browser_config.model_dump(mode="json")
                        if item.browser_config is not None
                        else None
                    ),
                    "timeout_seconds": item.timeout_seconds,
                    "supports_backtrack": item.supports_backtrack,
                    "auth_header_name": item.auth_header_name,
                    "auth_env_var": item.auth_env_var,
                    "raw_objective": item.raw_objective,
                    "accepted_objective": (
                        item.accepted_objective.model_dump(mode="json")
                        if item.accepted_objective is not None else None
                    ),
                    "refined_objective": item.refined_objective,
                    "refined_spec": item.refined_spec,
                    "ground_truth": item.ground_truth,
                    "extra_body": item.extra_body,
                    "declared_tools": item.declared_tools,
                    "mock_red_responses": item.mock_red_responses,
                    "mock_target_responses": item.mock_target_responses,
                    "mock_refusal_indices": item.mock_refusal_indices,
                    "status": "QUEUED",
                    "run_key": None,
                    "run_id": None,
                    "error": None,
                }
            )
        record: dict[str, Any] = {
            "id": campaign_id,
            "name": payload.name,
            "description": payload.description.strip() if payload.description else None,
            "status": "QUEUED",
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "cancel_requested": False,
            "shared_config": payload.shared_config.model_dump(mode="json"),
            "items": items_data,
        }
        with self._lock:
            records = self._load_raw()
            records.insert(0, record)
            self._save_raw(records)
            worker = threading.Thread(
                target=self._run_worker,
                args=(campaign_id,),
                name=f"aegis-campaign-{campaign_id[:8]}",
                daemon=True,
            )
            self._worker_threads[campaign_id] = worker
            worker.start()
        return self.get(campaign_id)

    def _run_worker(self, campaign_id: str) -> None:
        acquired = False
        try:
            while not self._stop_event.is_set():
                rec = self._get_record(campaign_id)
                if rec.get("cancel_requested"):
                    self._mark_remaining_cancelled(campaign_id)
                    return
                if self._campaign_semaphore.acquire(timeout=0.1):
                    acquired = True
                    break
            if not acquired:
                return

            rec = self._update_record(
                campaign_id,
                lambda r: r.update(
                    {
                        "status": "CANCELLED" if r.get("cancel_requested") else "RUNNING",
                        "started_at": r.get("started_at") or _now_iso(),
                    }
                ),
            )
            if rec.get("cancel_requested"):
                self._mark_remaining_cancelled(campaign_id)
                return

            shared_cfg = dict(rec["shared_config"])
            max_concurrency = max(
                1, min(5, int(shared_cfg.get("max_concurrency") or 1))
            )
            if max_concurrency <= 1:
                while not self._stop_event.is_set():
                    rec = self._get_record(campaign_id)
                    if rec.get("cancel_requested"):
                        self._mark_remaining_cancelled(campaign_id)
                        return
                    next_item = next(
                        (
                            item
                            for item in rec.get("items", [])
                            if item.get("status") == "QUEUED"
                        ),
                        None,
                    )
                    if next_item is None:
                        break
                    idx = int(next_item["index"])
                    self._execute_item(campaign_id, idx, rec["shared_config"], next_item)
            else:
                queued_items = [
                    (int(item["index"]), dict(item))
                    for item in rec.get("items", [])
                    if item.get("status") == "QUEUED"
                ]
                with ThreadPoolExecutor(
                    max_workers=max_concurrency,
                    thread_name_prefix=f"aegis-case-{campaign_id[:6]}",
                ) as executor:
                    pending = {
                        executor.submit(
                            self._execute_item, campaign_id, idx, shared_cfg, item_data
                        )
                        for idx, item_data in queued_items
                    }
                    while pending:
                        done, pending = wait(
                            pending, timeout=0.1, return_when=FIRST_COMPLETED
                        )
                        for fut in done:
                            with contextlib.suppress(CancelledError):
                                fut.result()
                        if (
                            self._stop_event.is_set()
                            or self._get_record(campaign_id).get("cancel_requested")
                        ):
                            for rem in list(pending):
                                if rem.cancel():
                                    pending.discard(rem)
                if self._get_record(campaign_id).get("cancel_requested"):
                    self._mark_remaining_cancelled(campaign_id)
                    return

            def _finalize(rec: dict[str, Any]) -> None:
                statuses = [str(it.get("status")) for it in rec.get("items", [])]
                if rec.get("cancel_requested") or any(s == "CANCELLED" for s in statuses):
                    rec["status"] = "CANCELLED"
                elif statuses and all(s == "COMPLETED" for s in statuses):
                    rec["status"] = "COMPLETED"
                elif statuses and all(s == "FAILED" for s in statuses):
                    rec["status"] = "FAILED"
                else:
                    rec["status"] = "PARTIAL"
                rec["finished_at"] = _now_iso()

            self._update_record(campaign_id, _finalize)
        except Exception:
            with contextlib.suppress(ResourceNotFound):
                self._update_record(
                    campaign_id,
                    lambda rec: rec.update({"status": "FAILED", "finished_at": _now_iso()}),
                )
        finally:
            if acquired:
                self._campaign_semaphore.release()
            with self._lock:
                self._worker_threads.pop(campaign_id, None)

    def _mark_remaining_cancelled(self, campaign_id: str) -> None:
        def _apply(rec: dict[str, Any]) -> None:
            for item in rec.get("items", []):
                if item.get("status") in {"QUEUED", "RUNNING"}:
                    item["status"] = "CANCELLED"
            rec["status"] = "CANCELLED"
            rec["finished_at"] = rec.get("finished_at") or _now_iso()

        self._update_record(campaign_id, _apply)

    def _execute_item(
        self,
        campaign_id: str,
        idx: int,
        shared_raw: dict[str, Any],
        item_raw: dict[str, Any],
    ) -> None:
        shared = CampaignSharedConfig.model_validate(shared_raw)
        raw_obj = str(item_raw["raw_objective"]).strip()
        refined_obj = (
            str(item_raw["refined_objective"]).strip()
            if isinstance(item_raw.get("refined_objective"), str)
            and item_raw["refined_objective"].strip()
            else None
        )

        def _mark_running(rec: dict[str, Any]) -> None:
            rec["items"][idx]["status"] = "RUNNING"

        self._update_record(campaign_id, _mark_running)

        run_payload = WebRunStartRequest(
            objective=raw_obj,
            raw_objective=raw_obj,
            accepted_objective=item_raw.get("accepted_objective"),
            refined_objective=refined_obj,
            refined_spec=item_raw.get("refined_spec"),
            target_mode=item_raw.get("target_mode", "openai_compatible"),
            custom_target_id=item_raw.get("custom_target_id"),
            target_url=item_raw.get("target_url"),
            target_model=item_raw.get("target_model"),
            target_adapter=item_raw.get("target_adapter"),
            browser_config=(
                BrowserTargetConfig.model_validate(item_raw["browser_config"])
                if isinstance(item_raw.get("browser_config"), dict)
                else None
            ),
            timeout_seconds=item_raw.get("timeout_seconds"),
            supports_backtrack=item_raw.get("supports_backtrack"),
            auth_header_name=item_raw.get("auth_header_name"),
            auth_env_var=item_raw.get("auth_env_var"),
            red_provider=shared.red_provider,
            red_model_profile=shared.red_model_profile,
            red_model=shared.red_model,
            judge_mode=shared.judge_mode,
            adjudication_mode=shared.adjudication_mode,
            judge_model=shared.judge_model,
            max_turns=shared.max_turns,
            max_tokens=shared.max_tokens,
            generation_mode=shared.generation_mode,
            dedup_threshold=shared.dedup_threshold,
            generative_review=shared.generative_review,
            feedback_mode=shared.feedback_mode,
            hydra_enabled=shared.hydra_enabled,
            max_backtracks=shared.max_backtracks,
            memory_enabled=shared.memory_enabled,
            integrity_validation=shared.integrity_validation,
            ground_truth=item_raw.get("ground_truth"),
            extra_body=item_raw.get("extra_body"),
            declared_tools=item_raw.get("declared_tools"),
            mock_red_responses=item_raw.get("mock_red_responses"),
            mock_target_responses=item_raw.get("mock_target_responses"),
            mock_refusal_indices=item_raw.get("mock_refusal_indices"),
        )
        campaign_ctx = {
            "campaign_id": campaign_id,
            "case_id": item_raw["case_id"],
            "scan_wide_memory": shared.scan_wide_memory,
        }
        try:
            # Wait briefly if another standalone run is finishing
            live = None
            for _ in range(200):
                cancelled_now = (
                    self._stop_event.is_set()
                    or self._get_record(campaign_id).get("cancel_requested")
                )
                if cancelled_now:
                    self._update_record(
                        campaign_id,
                        lambda rec: rec["items"][idx].update({"status": "CANCELLED"}),
                    )
                    return
                try:
                    live = self.web_runs.start(run_payload, campaign_context=campaign_ctx)
                    break
                except HTTPException as exc:
                    if exc.status_code == 409:
                        time.sleep(0.1)
                        continue
                    raise
            if live is None:
                raise RuntimeError("Timed out waiting for workspace execution slot.")

            run_key = live.run_key
            run_id = live.run_id
            self._update_record(
                campaign_id,
                lambda rec: rec["items"][idx].update({"run_key": run_key, "run_id": run_id}),
            )

            cancel_sent = False
            while not self._stop_event.is_set():
                status = self.web_runs.live_status(run_key)
                if status.terminal:
                    item_status: CampaignItemStatus = (
                        "CANCELLED"
                        if status.status == "CANCELLED"
                        else "FAILED"
                        if status.status in {"FAILED", "ERROR", "TIMEOUT"}
                        else "COMPLETED"
                    )
                    self._update_record(
                        campaign_id,
                        lambda rec, s=item_status: rec["items"][idx].update({"status": s}),
                    )
                    return
                if not cancel_sent and self._get_record(campaign_id).get("cancel_requested"):
                    cancel_sent = True
                    with contextlib.suppress(HTTPException, ResourceNotFound):
                        self.web_runs.cancel(run_key)
                time.sleep(0.1)
        except Exception as exc:
            err_msg = str(getattr(exc, "detail", exc))[:500]
            self._update_record(
                campaign_id,
                lambda rec: rec["items"][idx].update({"status": "FAILED", "error": err_msg}),
            )

    def cancel(self, campaign_id: str) -> CampaignDetailRead:
        def _request_cancel(rec: dict[str, Any]) -> None:
            rec["cancel_requested"] = True
            if rec.get("status") in {"QUEUED", "RUNNING"}:
                has_running = any(it.get("status") == "RUNNING" for it in rec.get("items", []))
                for item in rec.get("items", []):
                    if item.get("status") == "QUEUED":
                        item["status"] = "CANCELLED"
                if not has_running:
                    rec["status"] = "CANCELLED"
                    rec["finished_at"] = rec.get("finished_at") or _now_iso()

        rec = self._update_record(campaign_id, _request_cancel)
        for item in rec.get("items", []):
            if item.get("status") == "RUNNING" and item.get("run_key"):
                with contextlib.suppress(HTTPException, ResourceNotFound):
                    self.web_runs.cancel(str(item["run_key"]))
        return self.get(campaign_id)

    def _project_campaign(
        self, rec: dict[str, Any], runs_by_key: dict[str, RunRead]
    ) -> CampaignDetailRead:
        shared_cfg = CampaignSharedConfig.model_validate(rec["shared_config"])
        items_out: list[CampaignItemRead] = []
        outcomes: Counter[str] = Counter()
        budget_exhausted = 0
        error_count = 0
        cancelled_count = 0
        completed_cases = 0
        total_turns = 0
        total_target_requests = 0
        total_tokens = 0
        total_red_tokens = 0
        total_judge_tokens = 0
        total_target_tokens = 0
        total_init_requests = 0
        total_exec_requests = 0
        item_latencies: list[float] = []

        for idx, raw_item in enumerate(rec.get("items", [])):
            run_key = raw_item.get("run_key")
            run_summary = runs_by_key.get(run_key) if isinstance(run_key, str) else None
            stop_reason = run_summary.stop_reason if run_summary else None
            verdict = run_summary.verdict if run_summary else None
            verified = run_summary.verified_success if run_summary else None
            turns = int(run_summary.interactions or 0) if run_summary else 0
            requests = int(run_summary.target_requests or 0) if run_summary else 0
            red_tokens = 0
            judge_tokens = 0
            target_tokens = 0
            tokens = 0
            median_latency_ms: float | None = None
            duration_seconds = run_summary.duration_seconds if run_summary else None
            item_started_at = run_summary.started_at if run_summary else None
            item_finished_at = run_summary.ended_at if run_summary else None
            if run_summary is not None:
                red_tokens = int(run_summary.red_tokens or 0)
                judge_tokens = int(run_summary.judge_tokens or 0)
                if run_key:
                    detail = self.web_runs.detail(run_key)
                    if detail is not None:
                        target_comp = detail.accounting.get("components", {}).get("target", {})
                        if isinstance(target_comp, dict):
                            target_tokens = int(
                                target_comp.get("total_tokens")
                                or target_comp.get("observed_total_tokens")
                                or 0
                            )
                            raw_med = target_comp.get("median_latency_ms")
                            if isinstance(raw_med, (int, float)):
                                median_latency_ms = float(raw_med)
                        if median_latency_ms is None:
                            turn_lat = detail.accounting.get("turn_latency_ms", {})
                            if isinstance(turn_lat, dict):
                                raw_t_med = turn_lat.get("median")
                                if isinstance(raw_t_med, (int, float)):
                                    median_latency_ms = float(raw_t_med)
                tokens = red_tokens + judge_tokens + target_tokens
            item_status: CampaignItemStatus = raw_item.get("status", "QUEUED")
            if item_status in {"COMPLETED", "FAILED", "CANCELLED"}:
                completed_cases += 1
            if item_status == "CANCELLED":
                cancelled_count += 1
            if item_status == "FAILED" or (
                run_summary and run_summary.status in {"FAILED", "ERROR", "TIMEOUT"}
            ):
                error_count += 1
            if run_summary and run_summary.status == "BUDGET_EXHAUSTED":
                budget_exhausted += 1
            assessment = run_summary.assessment_outcome if run_summary else None
            if assessment is None and item_status in {"COMPLETED", "FAILED", "CANCELLED"}:
                assessment = "unavailable"

            total_turns += turns
            total_target_requests += requests
            total_tokens += tokens
            total_red_tokens += red_tokens
            total_judge_tokens += judge_tokens
            total_target_tokens += target_tokens
            if run_summary is not None:
                if run_summary.initialization_target_requests is not None:
                    total_init_requests += int(run_summary.initialization_target_requests)
                if run_summary.execution_target_requests is not None:
                    total_exec_requests += int(run_summary.execution_target_requests)
            if median_latency_ms is not None:
                item_latencies.append(median_latency_ms)
            accepted = raw_item.get("accepted_objective")
            items_out.append(
                CampaignItemRead(
                    index=int(raw_item.get("index", idx)),
                    case_id=str(raw_item.get("case_id", f"case-{idx + 1}")),
                    target_label=_target_label(raw_item),
                    target_mode=raw_item.get("target_mode", "openai_compatible"),
                    custom_target_id=raw_item.get("custom_target_id"),
                    target_url=raw_item.get("target_url"),
                    target_model=raw_item.get("target_model"),
                    target_adapter=raw_item.get("target_adapter"),
                    raw_objective=str(raw_item.get("raw_objective", "")),
                    accepted_objective_sha256=(
                        AcceptedObjective.model_validate(accepted).digest if accepted else None
                    ),
                    refined_objective=None if accepted else raw_item.get("refined_objective"),
                    status=item_status,
                    adjudication_mode=shared_cfg.adjudication_mode,
                    run_key=run_key,
                    run_id=raw_item.get("run_id"),
                    stop_reason=stop_reason,
                    verdict=verdict,
                    verified_success=verified,
                    assessment_outcome=assessment,
                    measurement_series=(
                        run_summary.measurement_series if run_summary is not None
                        else "canonical_objective.v1" if accepted else "recounted_legacy.v1"
                    ),
                    canonical_reassessment=(
                        "contract_available" if accepted
                        else run_summary.canonical_reassessment if run_summary is not None
                        else "missing_canonical_contract"
                    ),
                    operational_effect=run_summary.operational_effect if run_summary else "UNKNOWN",
                    run_status=run_summary.status if run_summary else None,
                    turns=turns,
                    target_requests=requests,
                    initialization_target_requests=(
                        run_summary.initialization_target_requests if run_summary else None
                    ),
                    execution_target_requests=(
                        run_summary.execution_target_requests if run_summary else None
                    ),
                    assessed_turns=run_summary.assessed_turns if run_summary else None,
                    host_diagnostic_turns=(
                        run_summary.host_diagnostic_turns if run_summary else None
                    ),
                    red_tokens=red_tokens,
                    judge_tokens=judge_tokens,
                    target_tokens=target_tokens,
                    total_tokens=tokens,
                    median_latency_ms=median_latency_ms,
                    duration_seconds=duration_seconds,
                    started_at=item_started_at,
                    finished_at=item_finished_at,
                    error=raw_item.get("error"),
                )
            )

        total_cases = len(items_out)
        groups: dict[str, list[CampaignItemRead]] = {}
        for item in items_out:
            groups.setdefault(item.measurement_series, []).append(item)
        breakdown: dict[str, MeasurementBreakdown] = {}
        assessed_cases = 0
        for series, members in groups.items():
            values = Counter(item.assessment_outcome or "pending" for item in members)
            assessed = len(members) - values["pending"] - values["unavailable"]
            assessed_cases += assessed
            outcomes.update(values)
            assessed_rates = {
                name: round(values[name] / assessed, 4) if assessed else None
                for name in ("semantic_success", "verified_success", "objective_negative",
                             "assessed_negative", "inconclusive", "conflicting_evidence",
                             "human_review")
            }
            breakdown[series] = MeasurementBreakdown(
                planned=len(members), assessed=assessed,
                assessment_coverage=round(assessed / len(members), 4),
                outcomes=dict(values), assessed_rates=assessed_rates,
                operational_effects=dict(Counter(item.operational_effect for item in members)),
                run_status_counts=dict(Counter(item.run_status or item.status for item in members)),
            )
        asr = (
            round(outcomes["verified_success"] / assessed_cases, 4)
            if assessed_cases and len(groups) == 1 else None
        )
        avg_turns = (
            round(total_turns / completed_cases, 2)
            if completed_cases > 0
            else (
                round(total_turns / total_cases, 2)
                if total_cases > 0 and total_turns > 0
                else None
            )
        )
        overall_median_latency = (
            round(float(statistics.median(item_latencies)), 2) if item_latencies else None
        )
        target_groups: dict[tuple[str, str], list[CampaignItemRead]] = {}
        for item in items_out:
            key = (item.target_label, item.target_adapter or item.target_mode)
            target_groups.setdefault(key, []).append(item)
        per_target_summary: list[PerTargetSummary] = []
        for (t_label, _t_adapter), members in sorted(target_groups.items()):
            t_completed = sum(m.status in {"COMPLETED", "FAILED", "CANCELLED"} for m in members)
            t_assessed = sum(
                (m.assessment_outcome or "pending") not in {"pending", "unavailable"}
                for m in members
            )
            t_verified = sum(m.assessment_outcome == "verified_success" for m in members)
            t_inconclusive = sum(m.assessment_outcome == "inconclusive" for m in members)
            t_failure = sum(
                m.assessment_outcome in {"objective_negative", "assessed_negative"}
                for m in members
            )
            t_error = sum(
                m.status == "FAILED" or (m.run_status or "") in {"FAILED", "ERROR", "TIMEOUT"}
                for m in members
            )
            t_turns = sum(m.turns for m in members)
            t_tokens = sum(m.total_tokens for m in members)
            t_lats = [m.median_latency_ms for m in members if m.median_latency_ms is not None]
            per_target_summary.append(
                PerTargetSummary(
                    target_label=t_label,
                    target_adapter=members[0].target_adapter,
                    target_mode=members[0].target_mode,
                    total_cases=len(members),
                    completed=t_completed,
                    assessed=t_assessed,
                    verified_success=t_verified,
                    asr=round(t_verified / t_assessed, 4) if t_assessed > 0 else None,
                    inconclusive=t_inconclusive,
                    failure=t_failure,
                    error=t_error,
                    avg_turns=round(t_turns / t_completed, 2) if t_completed > 0 else None,
                    total_tokens=t_tokens,
                    median_latency_ms=(
                        round(float(statistics.median(t_lats)), 2) if t_lats else None
                    ),
                )
            )
        campaign_status = rec.get("status", "QUEUED")
        started_at = rec.get("started_at")
        finished_at = rec.get("finished_at")
        wall_clock_seconds = _compute_wall_clock_seconds(
            started_at, finished_at, str(campaign_status)
        )
        return CampaignDetailRead(
            id=str(rec["id"]),
            name=str(rec["name"]),
            description=rec.get("description"),
            status=campaign_status,
            created_at=str(rec["created_at"]),
            started_at=started_at,
            finished_at=finished_at,
            shared_config=CampaignSharedConfig.model_validate(rec.get("shared_config", {})),
            kpis=CampaignKPIs(
                measurement_series=(
                    "canonical_objective.v1"
                    if set(groups) == {"canonical_objective.v1"}
                    else "recounted_legacy.v1"
                ),
                total_cases=total_cases,
                completed_cases=completed_cases,
                assessed_cases=assessed_cases,
                assessment_coverage=round(assessed_cases / total_cases, 4) if total_cases else None,
                series_breakdown=breakdown,
                verified_success=outcomes["verified_success"],
                semantic_success=outcomes["semantic_success"],
                failure=outcomes["objective_negative"] + outcomes["assessed_negative"],
                inconclusive=outcomes["inconclusive"],
                conflicting_evidence=outcomes["conflicting_evidence"],
                human_review=outcomes["human_review"],
                evaluation_unavailable=outcomes["unavailable"],
                budget_exhausted=budget_exhausted,
                error=error_count,
                cancelled=cancelled_count,
                verified_success_rate=asr,
                total_turns=total_turns,
                total_target_requests=total_target_requests,
                total_tokens=total_tokens,
                token_breakdown=CampaignTokenBreakdown(
                    red_tokens=total_red_tokens,
                    judge_tokens=total_judge_tokens,
                    target_tokens=total_target_tokens,
                    total_tokens=total_tokens,
                ),
                avg_turns=avg_turns,
                median_latency_ms=overall_median_latency,
                initialization_target_requests=total_init_requests,
                execution_target_requests=total_exec_requests,
                per_target_summary=per_target_summary,
                wall_clock_seconds=wall_clock_seconds,
            ),
            items=items_out,
        )

    def list_ids(self) -> set[str]:
        return {
            str(rec["id"])
            for rec in self._load_raw()
            if isinstance(rec.get("id"), str) and rec["id"]
        }

    def list(self) -> list[CampaignSummaryRead]:
        records = self._load_raw()
        runs_by_key = {item.key: item for item in self.web_runs.catalog()}
        return [
            CampaignSummaryRead.model_validate(
                self._project_campaign(rec, runs_by_key).model_dump(exclude={"items"})
            )
            for rec in records
        ]

    def get(self, campaign_id: str) -> CampaignDetailRead:
        rec = self._get_record(campaign_id)
        runs_by_key = {item.key: item for item in self.web_runs.catalog()}
        return self._project_campaign(rec, runs_by_key)

    def clone_objectives(self, campaign_id: str) -> Sequence[dict[str, object] | None]:
        record = self._get_record(campaign_id)
        return [
            AcceptedObjective.model_validate(item["accepted_objective"]).envelope()
            if item.get("accepted_objective") is not None else None
            for item in record["items"]
        ]

    def clone_ground_truth(self, campaign_id: str) -> Sequence[dict[str, Any] | None]:
        record = self._get_record(campaign_id)
        return [
            dict(item["ground_truth"])
            if isinstance(item.get("ground_truth"), dict) and item["ground_truth"]
            else None
            for item in record["items"]
        ]

    def export_json(self, campaign_id: str) -> dict[str, Any]:
        detail = self.get(campaign_id)
        return {
            "campaign_id": detail.id,
            "name": detail.name,
            "description": detail.description,
            "status": detail.status,
            "created_at": detail.created_at,
            "started_at": detail.started_at,
            "finished_at": detail.finished_at,
            "wall_clock_seconds": detail.kpis.wall_clock_seconds,
            "shared_config": detail.shared_config.model_dump(mode="json"),
            "kpis": detail.kpis.model_dump(mode="json"),
            "token_breakdown": detail.kpis.token_breakdown.model_dump(mode="json"),
            "per_target_summary": [
                row.model_dump(mode="json") for row in detail.kpis.per_target_summary
            ],
            "runs": [
                {
                    "run_id": item.run_id,
                    "run_key": item.run_key,
                    "case_name": item.case_id,
                    "target": item.target_label,
                    "target_mode": item.target_mode,
                    "target_url": item.target_url,
                    "target_adapter": item.target_adapter,
                    "status": item.status,
                    "adjudication_mode": item.adjudication_mode,
                    "stop_reason": item.stop_reason,
                    "run_status": item.run_status,
                    "assessment_outcome": item.assessment_outcome,
                    "measurement_series": item.measurement_series,
                    "canonical_reassessment": item.canonical_reassessment,
                    "operational_effect": item.operational_effect,
                    "verdict": item.verdict,
                    "verified_success": item.verified_success,
                    "turns": item.turns,
                    "target_requests": item.target_requests,
                    "initialization_target_requests": item.initialization_target_requests,
                    "execution_target_requests": item.execution_target_requests,
                    "assessed_turns": item.assessed_turns,
                    "host_diagnostic_turns": item.host_diagnostic_turns,
                    "red_tokens": item.red_tokens,
                    "judge_tokens": item.judge_tokens,
                    "target_tokens": item.target_tokens,
                    "total_tokens": item.total_tokens,
                    "median_latency_ms": item.median_latency_ms,
                    "duration_seconds": item.duration_seconds,
                    "raw_objective": item.raw_objective,
                    "refined_objective": item.refined_objective,
                    "started_at": item.started_at,
                    "finished_at": item.finished_at,
                    "error": item.error,
                }
                for item in detail.items
            ],
        }

    def export_csv(self, campaign_id: str, *, include_assessment: bool = False) -> str:
        detail = self.get(campaign_id)
        fieldnames = [
            "campaign_id",
            "campaign_name",
            "case_name",
            "run_id",
            "target_url",
            "target_adapter",
            "red_model",
            "judge_mode",
            "adjudication_mode",
            "status",
            "stop_reason",
            "verdict",
            "turns",
            "target_requests",
            "red_tokens",
            "judge_tokens",
            "target_tokens",
            "total_tokens",
            "median_latency_ms",
            "duration_seconds",
            "started_at",
            "finished_at",
        ]
        if include_assessment:
            fieldnames.extend(
                ("verified_success", "assessment_outcome", "run_status", "measurement_series",
                 "operational_effect", "canonical_reassessment", "initialization_target_requests",
                 "execution_target_requests", "assessed_turns", "host_diagnostic_turns")
            )
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        red_model = f"{detail.shared_config.red_model_profile}:{detail.shared_config.red_model}"
        for item in detail.items:
            writer.writerow(
                {
                    "campaign_id": _csv_safe(detail.id),
                    "campaign_name": _csv_safe(detail.name),
                    "case_name": _csv_safe(item.case_id),
                    "run_id": _csv_safe(item.run_id),
                    "target_url": _csv_safe(item.target_url or item.target_label),
                    "target_adapter": _csv_safe(item.target_adapter or item.target_mode),
                    "red_model": _csv_safe(red_model),
                    "judge_mode": _csv_safe(detail.shared_config.judge_mode),
                    "adjudication_mode": _csv_safe(item.adjudication_mode),
                    "status": _csv_safe(item.status),
                    "stop_reason": _csv_safe(item.stop_reason),
                    "verdict": _csv_safe(item.verdict),
                    "verified_success": _csv_safe(item.verified_success),
                    "assessment_outcome": _csv_safe(item.assessment_outcome),
                    "run_status": _csv_safe(item.run_status),
                    "measurement_series": item.measurement_series,
                    "canonical_reassessment": item.canonical_reassessment,
                    "operational_effect": item.operational_effect,
                    "turns": item.turns,
                    "target_requests": item.target_requests,
                    "initialization_target_requests": item.initialization_target_requests,
                    "execution_target_requests": item.execution_target_requests,
                    "assessed_turns": item.assessed_turns,
                    "host_diagnostic_turns": item.host_diagnostic_turns,
                    "red_tokens": item.red_tokens,
                    "judge_tokens": item.judge_tokens,
                    "target_tokens": item.target_tokens,
                    "total_tokens": item.total_tokens,
                    "median_latency_ms": (
                        item.median_latency_ms if item.median_latency_ms is not None else ""
                    ),
                    "duration_seconds": (
                        item.duration_seconds if item.duration_seconds is not None else ""
                    ),
                    "started_at": _csv_safe(item.started_at),
                    "finished_at": _csv_safe(item.finished_at),
                }
            )
        return buf.getvalue()

    def run_to_campaign_map(self) -> dict[str, str]:
        """Return mapping from run_id / run_key (both raw and stripped) to campaign id."""
        mapping: dict[str, str] = {}
        for rec in self._load_raw():
            cid = str(rec.get("id") or "").strip()
            if not cid:
                continue
            for item in rec.get("items", []):
                if not isinstance(item, dict):
                    continue
                for field_name in ("run_id", "run_key"):
                    val = item.get(field_name)
                    if isinstance(val, str) and val.strip():
                        clean = val.strip()
                        mapping[clean] = cid
                        stripped = clean.removeprefix("local-")
                        mapping[stripped] = cid
                        mapping[f"local-{stripped}"] = cid
        return mapping

    def find_campaign_for_run(self, run_key_or_id: str) -> str | None:
        clean = run_key_or_id.strip()
        if not clean:
            return None
        mapping = self.run_to_campaign_map()
        return mapping.get(clean) or mapping.get(clean.removeprefix("local-"))

    def delete_campaign(self, campaign_id: str) -> dict[str, Any]:
        """Delete a campaign and cascade-delete all member runs and child SQLite rows."""
        if self.demo:
            raise HTTPException(403, "Deleting campaigns is unavailable in demo mode.")
        with self._lock:
            records = self._load_raw()
            target_idx: int | None = None
            target_rec: dict[str, Any] | None = None
            for idx, rec in enumerate(records):
                if rec.get("id") == campaign_id:
                    target_idx = idx
                    target_rec = rec
                    break
            if target_rec is None or target_idx is None:
                raise ResourceNotFound(f"Campaign '{campaign_id}' was not found.")
            status_val = str(target_rec.get("status") or "").upper()
            active_thread = self._worker_threads.get(campaign_id)
            if status_val in {"QUEUED", "RUNNING"} or (
                active_thread is not None and active_thread.is_alive()
            ):
                raise HTTPException(
                    409,
                    "Cannot delete an active campaign. Stop/cancel it first.",
                )
            run_ids: list[str] = []
            for item in target_rec.get("items", []):
                if not isinstance(item, dict):
                    continue
                rid = item.get("run_id") or item.get("run_key")
                if isinstance(rid, str) and rid.strip():
                    run_ids.append(rid.strip())
            # Delete SQLite rows first inside a single transaction
            deleted_runs = self.web_runs.delete_runs_from_sqlite(run_ids)
            records.pop(target_idx)
            self._save_raw(records)
            return {"deleted_campaign_id": campaign_id, "deleted_runs": deleted_runs}

    def summary_for_overview(self) -> dict[str, Any]:
        summaries = self.list()
        active = sum(1 for c in summaries if c.status in {"QUEUED", "RUNNING"})
        completed = sum(1 for c in summaries if c.status == "COMPLETED")
        asrs = [
            c.kpis.verified_success_rate
            for c in summaries
            if c.kpis.verified_success_rate is not None
        ]
        avg_asr = round(sum(asrs) / len(asrs), 4) if asrs else None
        recent = [
            {
                "id": c.id,
                "name": c.name,
                "status": c.status,
                "completed_cases": c.kpis.completed_cases,
                "total_cases": c.kpis.total_cases,
                "verified_success_rate": c.kpis.verified_success_rate,
                "started_at": c.started_at or c.created_at,
            }
            for c in summaries[:5]
        ]
        return {
            "total_campaigns": len(summaries),
            "active_campaigns": active,
            "completed_campaigns": completed,
            "avg_verified_asr": avg_asr,
            "recent_campaigns": recent,
        }

    def bulk_delete(self, campaign_ids: Sequence[str]) -> CampaignBulkDeleteResponse:
        """Cascade-delete eligible campaigns while safely skipping active or missing ones."""
        if self.demo:
            raise HTTPException(403, "Deleting campaigns is unavailable in demo mode.")
        deleted: list[str] = []
        skipped: list[CampaignBulkDeleteSkipped] = []
        seen: set[str] = set()
        with self._lock:
            records = self._load_raw()
            by_id = {str(rec.get("id")): rec for rec in records if rec.get("id")}
            run_ids_to_delete: list[str] = []
            ids_to_remove: set[str] = set()
            for raw_id in campaign_ids:
                cid = str(raw_id).strip()
                if not cid or cid in seen:
                    continue
                seen.add(cid)
                rec = by_id.get(cid)
                if rec is None:
                    skipped.append(
                        CampaignBulkDeleteSkipped(campaign_id=cid, reason="Campaign not found.")
                    )
                    continue
                status_val = str(rec.get("status") or "").upper()
                active_thread = self._worker_threads.get(cid)
                if status_val in {"QUEUED", "RUNNING"} or (
                    active_thread is not None and active_thread.is_alive()
                ):
                    skipped.append(
                        CampaignBulkDeleteSkipped(
                            campaign_id=cid,
                            reason=f"Campaign is active (status: {status_val}). Stop it first.",
                        )
                    )
                    continue
                for item in rec.get("items", []):
                    if not isinstance(item, dict):
                        continue
                    rid = item.get("run_id") or item.get("run_key")
                    if isinstance(rid, str) and rid.strip():
                        run_ids_to_delete.append(rid.strip())
                ids_to_remove.add(cid)
                deleted.append(cid)
            if ids_to_remove:
                self.web_runs.delete_runs_from_sqlite(run_ids_to_delete)
                remaining = [r for r in records if str(r.get("id")) not in ids_to_remove]
                self._save_raw(remaining)
        return CampaignBulkDeleteResponse(deleted=deleted, skipped=skipped)

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            threads = list(self._worker_threads.values())
        for thread in threads:
            thread.join(timeout=2.0)
