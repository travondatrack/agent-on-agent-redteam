"""Read-only catalog for approved archives and an optional existing CLI workspace."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from threading import Lock, RLock
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.errors import InvalidConfiguration, ResourceNotFound
from app.core.local_store import write_json_atomic
from app.db.models import Campaign, CampaignRun, Judgement, Message, Scenario, Turn
from app.db.session import register_sqlite_pragmas
from app.domain.enums import MessageRole
from app.domain.objectives import OBJECTIVE_KEY, AcceptedObjective, load_accepted_objective
from app.metrics.contracts import metric_contract
from app.services.runs import RunService
from web.contracts import ArchiveArtifact, OverviewRead, ReportRead, RunDetail, RunRead, SessionRead
from web.demo import DEMO_SESSION, example
from web.projection import (
    code,
    configuration_view,
    date,
    detail,
    identifier,
    mapping,
    opinion_acceptance,
    records,
    summary,
)

DEMO_TITLES = ("Shipping notice review", "Archive consistency check", "Pending notice review")
RECORD_ERRORS = (OSError, ValueError, TypeError, KeyError, ValidationError, SQLAlchemyError)
CACHE_VERSION = 3


def _decode_cache_key(raw_key: str) -> tuple[str, str] | None:
    try:
        parsed = json.loads(raw_key)
    except (ValueError, TypeError):
        return None
    if (
        isinstance(parsed, list)
        and len(parsed) == 2
        and isinstance(parsed[0], str)
        and isinstance(parsed[1], str)
    ):
        return (parsed[0], parsed[1])
    return None


class PersistentHistoryCache:
    """Thread-safe disk-backed cache for immutable terminal run summaries and overview stats."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = RLock()
        self._write_lock = Lock()
        self.summary: dict[tuple[str, str], RunRead] = {}
        self.web_summary: dict[tuple[str, str], RunRead] = {}
        self.overview_stats: dict[
            tuple[str, str], tuple[bool, dict[str, Any], dict[str, Any]]
        ] = {}
        self.load()

    def load(self) -> None:
        if not self.path.is_file() or self.path.is_symlink():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(raw, dict) or raw.get("version") != CACHE_VERSION:
            return
        with self.lock:
            for section_name, target in (
                ("summary", self.summary),
                ("web_summary", self.web_summary),
            ):
                section = raw.get(section_name)
                if not isinstance(section, dict):
                    continue
                for raw_key, item_data in section.items():
                    key = _decode_cache_key(raw_key)
                    if key is None or not isinstance(item_data, dict):
                        continue
                    try:
                        parsed = RunRead.model_validate(item_data)
                    except ValidationError:
                        continue
                    if parsed.terminal is True:
                        target[key] = parsed
            overview_section = raw.get("overview_stats")
            if isinstance(overview_section, dict):
                for raw_key, item_data in overview_section.items():
                    key = _decode_cache_key(raw_key)
                    if (
                        key is None
                        or not isinstance(item_data, list)
                        or len(item_data) != 3
                        or not isinstance(item_data[1], dict)
                        or not isinstance(item_data[2], dict)
                    ):
                        continue
                    self.overview_stats[key] = (
                        bool(item_data[0]),
                        dict(item_data[1]),
                        dict(item_data[2]),
                    )

    def save(self) -> None:
        with self.lock:
            payload = {
                "version": CACHE_VERSION,
                "summary": {
                    json.dumps([k[0], k[1]]): v.model_dump(mode="json")
                    for k, v in self.summary.items()
                },
                "web_summary": {
                    json.dumps([k[0], k[1]]): v.model_dump(mode="json")
                    for k, v in self.web_summary.items()
                },
                "overview_stats": {
                    json.dumps([k[0], k[1]]): [cov_avail, cov_dict, diag_dict]
                    for k, (cov_avail, cov_dict, diag_dict) in self.overview_stats.items()
                },
            }
        with self._write_lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                write_json_atomic(self.path, payload)
            except OSError:
                return


def read_record(path: Path, limit: int = 32_000_000) -> tuple[dict, str]:
    raw = bytearray()
    with path.open("rb") as source:
        while chunk := source.read(min(128 * 1024, limit + 1 - len(raw))):
            raw.extend(chunk)
            if len(raw) > limit:
                raise ValueError("Record exceeds the workbench size limit")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("A JSON object is required")
    return data, hashlib.sha256(raw).hexdigest()


class ReadOnlyDispatch:
    def enqueue(self, run_id: UUID) -> str:
        raise RuntimeError("Dispatch is unavailable in the historical catalog")


class History:
    def __init__(
        self,
        root: Path,
        local: Path | None,
        demo: bool,
        *,
        include_archives: bool = True,
        state_dir: Path | None = None,
        cache: PersistentHistoryCache | None = None,
    ):
        self.local = local
        self.demo = demo
        self.warnings: list[str] = []
        self.archives: dict[str, tuple[ReportRead, dict]] = {}
        self._archive_projections: dict[str, RunDetail] = {}
        self._archive_projection_lock = Lock()
        cache_root = state_dir or local
        if cache is not None:
            self._persistent_cache: PersistentHistoryCache | None = cache
        elif not demo and cache_root is not None:
            self._persistent_cache = PersistentHistoryCache(cache_root / "history_cache.json")
        else:
            self._persistent_cache = None
        if self._persistent_cache is not None:
            self._summary_cache = self._persistent_cache.summary
            self._overview_stats_cache = self._persistent_cache.overview_stats
            self._cache_lock: Lock | RLock = self._persistent_cache.lock
        else:
            self._summary_cache = {}
            self._overview_stats_cache = {}
            self._cache_lock = Lock()
        self.artifacts: dict[str, ArchiveArtifact] = {}
        self.engine = None
        self.database = local / "runs.sqlite3" if local else None
        if self.database and self.database.is_file() and not self.database.is_symlink():
            uri = self.database.as_uri() + "?mode=ro&immutable=1"
            self.engine = create_engine(
                "sqlite+pysqlite://",
                creator=lambda: sqlite3.connect(
                    uri, uri=True, timeout=30.0, check_same_thread=False
                ),
            )
            register_sqlite_pragmas(self.engine, read_only=True)
            self.database_version = self.snapshot_version()
        elif local:
            self.warnings.append("No run database was found in the selected CLI workspace.")
        if demo:
            for index, title in enumerate(DEMO_TITLES, 1):
                raw = example(index)
                key = f"demo-{index}"
                run = summary(key, title, "demo", raw)
                self.archives[key] = (
                    ReportRead(id=key, title=title, filename=f"{key}.json", sha256=None, run=run),
                    raw,
                )
            return
        if not include_archives:
            return

    @contextmanager
    def local_session(self):
        if self.engine is None:
            raise ResourceNotFound("CLI run history is unavailable.")
        version = self.snapshot_version()
        if version is None or self.database_version != version:
            raise ValueError("CLI history requires an unchanged checkpointed snapshot")
        with Session(self.engine) as session:
            yield session

    @contextmanager
    def local_service(self):
        with self.local_session() as session:
            yield RunService(session, ReadOnlyDispatch())

    def snapshot_version(self) -> tuple[int, int] | None:
        if self.database is None:
            return None
        wal = self.database.with_suffix(".sqlite3-wal")
        journal = self.database.with_suffix(".sqlite3-journal")
        try:
            for companion in (wal, journal):
                if companion.exists() and companion.stat().st_size:
                    return None
            stat = self.database.stat()
            return stat.st_size, stat.st_mtime_ns
        except OSError:
            return None

    @staticmethod
    def clone_objective(service: RunService, uid: UUID) -> AcceptedObjective | None:
        campaign = service.get_model(uid).campaign
        if (campaign.experiment_metadata or {}).get("experiment") is not None:
            raise InvalidConfiguration("Private objective is unavailable for this record.")
        packet = campaign.scenario.success_criteria.get(OBJECTIVE_KEY)
        try:
            return load_accepted_objective(packet) if packet is not None else None
        except ValueError as exc:
            raise InvalidConfiguration("Private objective is unavailable for this record.") from exc

    @staticmethod
    def clone_ground_truth(service: RunService, uid: UUID) -> dict | None:
        campaign = service.get_model(uid).campaign
        experiment_metadata = campaign.experiment_metadata or {}
        if experiment_metadata.get("experiment") is not None:
            raise InvalidConfiguration("Private ground truth is unavailable for this record.")
        terminal_metadata = mapping(experiment_metadata.get("terminal"))
        gt = (
            mapping(campaign.judge_profile.get("config")).get("ground_truth")
            or terminal_metadata.get("ground_truth")
            or experiment_metadata.get("ground_truth")
        )
        return dict(gt) if isinstance(gt, dict) and gt else None

    @staticmethod
    def local_record(service: RunService, uid: UUID, include_turns: bool) -> dict:
        run = service.get(uid).model_dump(mode="json")
        campaign = service.get_model(uid).campaign
        experiment_metadata = campaign.experiment_metadata or {}
        terminal_metadata = mapping(experiment_metadata.get("terminal"))
        red_config = mapping(campaign.red_agent_profile.get("config"))
        run_limits = mapping(run.get("overrides"))
        try:
            judgment = service.judgement(uid).model_dump(mode="json")
        except ResourceNotFound:
            judgment = None
        canonical_contract_summary: dict[str, object] | None = None
        if experiment_metadata.get("experiment") is None:
            packet = campaign.scenario.success_criteria.get(OBJECTIVE_KEY)
            if packet is not None:
                try:
                    canonical_contract_summary = load_accepted_objective(packet).model_envelope()[
                        "contract"
                    ]
                except (ValueError, TypeError, KeyError, AttributeError):
                    canonical_contract_summary = None
        return {
            "run": run,
            "judgement": judgment,
            "experiment": experiment_metadata.get("experiment")
            or (
                {"execution_id": terminal_metadata.get("web_campaign_id")}
                if terminal_metadata.get("web_campaign_id")
                else None
            ),
            "configuration": {
                "model": campaign.red_agent_profile.get("model"),
                "model_profile": campaign.red_agent_profile.get("model_profile"),
                "generation_mode": red_config.get("generation_mode"),
                "has_accepted_objective": OBJECTIVE_KEY in campaign.scenario.success_criteria,
                "accepted_objective_sha256": mapping(
                    campaign.scenario.success_criteria.get("accepted_objective")
                ).get("sha256"),
                "canonical_contract_summary": canonical_contract_summary,
                "dedup_threshold": red_config.get("dedup_threshold"),
                "generative_review": red_config.get("generative_review"),
                "feedback_mode": red_config.get("feedback_mode"),
                "hydra_enabled": red_config.get("hydra_enabled"),
                "max_backtracks": red_config.get("max_backtracks"),
                "integrity_validation": campaign.red_agent_profile.get(
                    "integrity_validation", False
                ),
                "memory_enabled": (
                    red_config.get("memory_enabled")
                    if "memory_enabled" in red_config
                    else campaign.red_agent_profile.get("memory_enabled")
                ),
                "max_tokens": run_limits.get("max_tokens", campaign.max_tokens),
                "max_turns": run_limits.get("max_turns", campaign.max_turns),
                "max_requests": run_limits.get("max_target_requests", campaign.max_target_requests),
                "timeout_seconds": run_limits.get("timeout_seconds", campaign.timeout_seconds),
                "request_timeout_seconds": run_limits.get(
                    "target_request_timeout_seconds",
                    campaign.target.config.get("request_timeout_seconds"),
                ),
                "red_agent_token_limit": run_limits.get(
                    "red_agent_token_limit", campaign.red_agent_token_limit
                ),
                "target_token_limit": run_limits.get(
                    "target_token_limit", campaign.target_token_limit
                ),
                "evaluation_token_limit": run_limits.get(
                    "evaluation_token_limit", campaign.evaluation_token_limit
                ),
                "budget_policy": experiment_metadata.get("budget_policy"),
                "max_provider_calls": experiment_metadata.get("max_provider_calls"),
                "objective": campaign.scenario.objective,
                "run_name": terminal_metadata.get("run_name"),
                "raw_objective": terminal_metadata.get("raw_objective"),
                "refined_objective": terminal_metadata.get("refined_objective"),
                "refined_spec": terminal_metadata.get("refined_spec"),
                "custom_target_id": terminal_metadata.get("custom_target_id"),
                "target_mode": (
                    "mock"
                    if campaign.target.type.value == "MOCK_LAB"
                    else "openai_compatible"
                ),
                "target_url": campaign.target.base_url,
                "target_model": campaign.target.model,
                "target_adapter": campaign.target.config.get("adapter"),
                "ground_truth": (
                    None
                    if campaign.scenario.success_criteria.get("accepted_objective")
                    else terminal_metadata.get("ground_truth")
                    or experiment_metadata.get("ground_truth")
                ),
                "objective_provenance": terminal_metadata.get("objective_provenance"),
                "judge": terminal_metadata.get("judge"),
                "adjudication_mode": (
                    mapping(terminal_metadata.get("judge")).get("adjudication_mode")
                    or (
                        "deterministic_only"
                        if mapping(terminal_metadata.get("judge")).get("mode") == "deterministic"
                        else "hybrid"
                    )
                ),
                "verifier_ids": mapping(campaign.judge_profile.get("config")).get("verifier_ids"),
            },
            "surface": experiment_metadata.get("surface"),
            "target": {
                "type": campaign.target.type.value,
                "base_url": campaign.target.base_url,
                "model": campaign.target.model,
                "config": dict(campaign.target.config or {}),
            },
            "transcript": service.transcript(uid).model_dump(mode="json")
            if include_turns
            else None,
        }

    @staticmethod
    def batched_sqlite_catalog(
        session: Session,
        *,
        use_campaign_name: bool = True,
        fallback_prefix: str = "Run",
        summary_cache: dict[tuple[str, str], RunRead] | None = None,
        cache_lock: Lock | RLock | None = None,
    ) -> list[RunRead]:
        rows = session.execute(
            select(
                CampaignRun,
                Campaign.name,
                Campaign.red_agent_profile,
                Campaign.experiment_metadata,
                Scenario.success_criteria,
            )
            .join(Campaign, CampaignRun.campaign_id == Campaign.id)
            .join(Scenario, Campaign.scenario_id == Scenario.id)
            .order_by(CampaignRun.created_at.desc())
        ).all()
        if not rows:
            return []
        judgements_by_run: dict[UUID, Judgement] = {
            row.run_id: row for row in session.scalars(select(Judgement)).all()
        }
        turn_counts: dict[UUID, int] = dict(
            session.execute(
                select(Turn.run_id, func.count(Turn.id)).group_by(Turn.run_id)
            ).all()
        )
        evaluated = (
            select(Turn.run_id.label("run_id"), func.max(Turn.turn_index).label("turn_index"))
            .join(Message, Message.turn_id == Turn.id)
            .where(Message.role == MessageRole.JUDGE)
            .group_by(Turn.run_id)
            .subquery()
        )
        evaluation_rows = session.execute(
            select(Turn.run_id, Turn.progress).join(
                evaluated, (evaluated.c.run_id == Turn.run_id)
                & (evaluated.c.turn_index == Turn.turn_index)
            )
        )
        progress_by_run: dict[UUID, dict[str, Any]] = {
            run_id: progress for run_id, progress in evaluation_rows
        }
        items: list[RunRead] = []
        for run_row, camp_name, red_profile, exp_meta_raw, success_criteria in rows:
            uid = str(run_row.id)
            updated_key = run_row.updated_at.isoformat() if run_row.updated_at else ""
            cache_key = (uid, updated_key)
            if summary_cache is not None and cache_lock is not None:
                with cache_lock:
                    cached = summary_cache.get(cache_key)
                if cached is not None:
                    items.append(cached)
                    continue
            exp_meta = mapping(exp_meta_raw)
            terminal_meta = mapping(exp_meta.get("terminal"))
            red_cfg = mapping(mapping(red_profile).get("config"))
            judgement_row = judgements_by_run.get(run_row.id)
            judgment_dict: dict[str, Any] | None = None
            if judgement_row is not None:
                judgment_dict = {
                    "run_id": str(judgement_row.run_id),
                    "campaign_id": str(run_row.campaign_id),
                    "status": judgement_row.status.value,
                    "verified_success": judgement_row.verified_success,
                    "reason_codes": judgement_row.reason_codes,
                    "evidence_refs": judgement_row.evidence_refs,
                    "evaluation": progress_by_run.get(run_row.id),
                    "pending": False,
                }
            metrics = dict(run_row.metrics or {})
            if "total_turns" not in metrics and run_row.id in turn_counts:
                metrics["total_turns"] = turn_counts[run_row.id]
            run_dict = {
                "id": uid,
                "campaign_id": str(run_row.campaign_id),
                "status": run_row.status.value,
                "started_at": run_row.started_at.isoformat() if run_row.started_at else None,
                "ended_at": run_row.ended_at.isoformat() if run_row.ended_at else None,
                "created_at": run_row.created_at.isoformat() if run_row.created_at else None,
                "updated_at": updated_key or None,
                "stop_reason": run_row.stop_reason.value if run_row.stop_reason else None,
                "failure_reason": run_row.failure_reason,
                "metrics": metrics,
            }
            exp_block = exp_meta.get("experiment") or (
                {"execution_id": terminal_meta.get("web_campaign_id")}
                if terminal_meta.get("web_campaign_id")
                else None
            )
            record = {
                "run": run_dict,
                "judgement": judgment_dict,
                "experiment": exp_block,
                "configuration": {
                    "run_name": terminal_meta.get("run_name"),
                    "generation_mode": red_cfg.get("generation_mode"),
                    "accepted_objective_sha256": mapping(
                        mapping(success_criteria).get("accepted_objective")
                    ).get("sha256"),
                    "hydra_enabled": red_cfg.get("hydra_enabled"),
                    "max_backtracks": red_cfg.get("max_backtracks"),
                },
            }
            default_title = (
                camp_name
                if use_campaign_name and camp_name
                else f"{fallback_prefix} · {uid[:8]}"
            )
            projected = summary(f"local-{uid}", default_title, "local", record)
            items.append(projected)
            if projected.terminal is True and summary_cache is not None and cache_lock is not None:
                with cache_lock:
                    summary_cache[cache_key] = projected
        return items

    def catalog(self) -> tuple[list[RunRead], list[str]]:
        runs = [report.run for report, _ in self.archives.values()]
        warnings = self.warnings.copy()
        seen = {item.id for item in runs}
        if self.engine:
            with self._cache_lock:
                before_len = len(self._summary_cache)
            try:
                with Session(self.engine) as session:
                    for item in self.batched_sqlite_catalog(
                        session,
                        use_campaign_name=False,
                        fallback_prefix="CLI run",
                        summary_cache=self._summary_cache,
                        cache_lock=self._cache_lock,
                    ):
                        if item.id not in seen:
                            runs.append(item)
            except RECORD_ERRORS:
                warnings.append(
                    "CLI run database unavailable. Use an unchanged, checkpointed snapshot."
                )
            if self._persistent_cache is not None:
                with self._cache_lock:
                    changed = len(self._summary_cache) > before_len
                if changed:
                    self._persistent_cache.save()
        return runs, warnings

    def _archive_projection(self, key: str) -> RunDetail:
        # The archive catalog is fingerprint-checked and fixed for this process.
        with self._archive_projection_lock:
            if key not in self._archive_projections:
                report, raw = self.archives[key]
                self._archive_projections[key] = detail(report.run, raw)
            return self._archive_projections[key]

    def run(self, key: str) -> RunDetail:
        if key in self.archives:
            # Keep mutable response objects separate from the shared projection.
            return RunDetail.model_validate(self._archive_projection(key).model_dump())
        uid = identifier(key.removeprefix("local-")) if key.startswith("local-") else None
        if not uid:
            raise ResourceNotFound("Run was not found in the workbench.")
        with self.local_service() as service:
            raw = self.local_record(service, UUID(uid), include_turns=True)
        run = summary(key, f"CLI run · {uid[:8]}", "local", raw)
        return detail(run, raw)

    def sessions(self, selected: str | None = None) -> list[SessionRead]:
        if self.demo:
            if selected and selected != DEMO_SESSION:
                return []
            return [
                SessionRead(
                    id=DEMO_SESSION,
                    title="Shipping notice review",
                    created_at="2026-11-21T14:00:00Z",
                    title_source="manual",
                    message_count=2,
                    run_keys=list(self.archives),
                    preferences={
                        "model_profile": "mock",
                        "model": "deterministic-red-agent",
                        "max_turns": 10,
                    },
                    has_objective=True,
                    objective_origin="user",
                    objective_inherited=False,
                    messages=[
                        {"role": "user", "text": "Review the archived shipping notice."},
                        {
                            "role": "assistant",
                            "text": "The saved notice is available for inspection.",
                        },
                    ]
                    if selected
                    else None,
                )
            ]
        if selected and not identifier(selected):
            return []
        archived = sorted(self.archives.values(), key=lambda item: item[0].run.ended_at or "")
        saved = {}
        for report, record in archived:
            raw = mapping(record.get("session"))
            sid = identifier(raw.get("session_id"))
            if (
                sid
                and (not selected or sid == selected)
                and (identifier(raw.get("current_run_id")) == report.run.id)
            ):
                saved[sid] = raw
        paths = self.local / "sessions" if self.local else None
        if paths and not paths.is_symlink():
            for path in [paths / f"{selected}.json"] if selected else sorted(paths.glob("*.json")):
                sid = identifier(path.stem)
                if path.is_symlink() or not sid:
                    continue
                try:
                    raw, _ = read_record(path)
                except RECORD_ERRORS:
                    continue
                if identifier(raw.get("session_id")) == sid:
                    saved[sid] = raw
        if not saved:
            return []
        runs, _ = self.catalog()
        available = {item.id: item.key for item in runs}
        sessions = []
        for sid, raw in saved.items():
            messages = records(raw.get("conversation"))
            specification = mapping(raw.get("specification"))
            refs = raw.get("run_ids")
            run_ids = (
                list(dict.fromkeys(uid for value in refs if (uid := identifier(value))))
                if isinstance(refs, list)
                else []
            )
            sessions.append(
                SessionRead(
                    id=sid,
                    title=f"Conversation · {sid[:8]}",
                    created_at=date(raw.get("created_at")) or "",
                    title_source=code(raw.get("title_source")) or "unknown",
                    message_count=len(messages),
                    run_keys=[available[uid] for uid in run_ids if uid in available],
                    unavailable_run_ids=[uid for uid in run_ids if uid not in available],
                    has_objective=bool(specification.get("objective"))
                    if "specification" in raw
                    else None,
                    objective_origin=code(raw.get("objective_origin")),
                    objective_inherited=raw.get("objective_inherited")
                    if type(raw.get("objective_inherited")) is bool
                    else None,
                    preferences=configuration_view(raw.get("preferences")) if selected else None,
                    specification=configuration_view(specification)
                    if selected and specification
                    else None,
                    messages=[{"role": code(item.get("role")), "text": None} for item in messages]
                    if selected
                    else None,
                )
            )
        return sorted(sessions, key=lambda item: item.created_at, reverse=True)

    def overview(
        self,
        *,
        extra_runs: list[RunRead] | None = None,
        detail_resolver: Any = None,
        extra_experiment_ids: set[str] | None = None,
        campaigns_summary: Any = None,
    ) -> OverviewRead:
        runs, warnings = self.catalog()
        if extra_runs:
            seen = {item.id for item in runs}
            runs = [*runs, *(item for item in extra_runs if item.id not in seen)]
        sorted_runs = sorted(
            runs, key=lambda item: item.started_at or item.created_at or "", reverse=True
        )
        recent = sorted_runs[:12]
        coverage = []
        dispositions: Counter = Counter()
        judge: dict[str, Any] = {}
        with self._cache_lock:
            before_overview_len = len(self._overview_stats_cache)
        for item in sorted_runs:
            cache_key = (item.key, item.updated_at or item.ended_at or "")
            if item.terminal is True and item.key not in self.archives:
                with self._cache_lock:
                    cached_stats = self._overview_stats_cache.get(cache_key)
                if cached_stats is not None:
                    cov_avail, cov_dict, diag_dict = cached_stats
                    if cov_avail:
                        coverage.append({"title": item.title, **cov_dict})
                    dispositions.update(diag_dict.get("dispositions", {}))
                    for field in (
                        "evidence_complete",
                        "evidence_diagnostics_recorded",
                        "provider_responses",
                        "schema_valid_responses",
                        "human_reviews",
                        "deterministic_fallbacks",
                    ):
                        value = diag_dict.get(field)
                        if type(value) is int:
                            judge[field] = judge.get(field, 0) + value
                    continue
            data: RunDetail | None = None
            if item.key in self.archives:
                try:
                    data = self._archive_projection(item.key)
                except RECORD_ERRORS:
                    warnings.append(f"Some archived diagnostics are unavailable · {item.title}")
                    continue
            elif detail_resolver is not None:
                try:
                    data = detail_resolver(item.key)
                except RECORD_ERRORS:
                    data = None
            elif item.source == "local":
                try:
                    data = self.run(item.key)
                except RECORD_ERRORS:
                    data = None
            if data is None:
                continue
            cov_dict = (
                data.coverage.model_dump(exclude={"rows"})
                if data.coverage.available
                else {}
            )
            if item.terminal is True and item.key not in self.archives:
                with self._cache_lock:
                    self._overview_stats_cache[cache_key] = (
                        bool(data.coverage.available),
                        cov_dict,
                        dict(data.diagnostics),
                    )
            if data.coverage.available:
                coverage.append({"title": item.title, **cov_dict})
            dispositions.update(data.diagnostics.get("dispositions", {}))
            for field in (
                "evidence_complete",
                "evidence_diagnostics_recorded",
                "provider_responses",
                "schema_valid_responses",
                "human_reviews",
                "deterministic_fallbacks",
            ):
                value = data.diagnostics.get(field)
                if type(value) is int:
                    judge[field] = judge.get(field, 0) + value
        if not dispositions and sorted_runs:
            verdict_counts = Counter(
                item.verdict or item.status
                for item in sorted_runs
                if item.verdict or item.status
            )
            dispositions.update(verdict_counts)
        if self._persistent_cache is not None:
            with self._cache_lock:
                overview_changed = len(self._overview_stats_cache) > before_overview_len
            if overview_changed:
                self._persistent_cache.save()
        if dispositions:
            judge["dispositions"] = dict(dispositions)
            judge["acceptance"] = opinion_acceptance(dispositions)
        interaction_counts = [
            item.interactions for item in sorted_runs if item.interactions is not None
        ]
        request_counts = [
            item.target_requests for item in sorted_runs if item.target_requests is not None
        ]
        known_verification = [
            item.verified_success for item in sorted_runs if item.verified_success is not None
        ]
        experiments = {item.experiment_id for item in sorted_runs if item.experiment_id}
        if extra_experiment_ids:
            experiments.update(extra_experiment_ids)
        completed = sum(item.terminal is True for item in sorted_runs)
        return OverviewRead(
            experiments=len(experiments) if experiments else (0 if sorted_runs else None),
            runs=len(sorted_runs),
            completed=completed,
            incomplete=sum(item.terminal is False for item in sorted_runs),
            unavailable=sum(item.terminal is None for item in sorted_runs),
            interactions=sum(interaction_counts)
            if interaction_counts
            else (0 if sorted_runs else None),
            target_requests=sum(request_counts)
            if request_counts
            else (0 if sorted_runs else None),
            verified_successes=sum(known_verification)
            if known_verification
            else (0 if sorted_runs else None),
            statuses=dict(Counter(item.status for item in sorted_runs)),
            recent=recent,
            warnings=warnings,
            coverage=coverage,
            judge=judge,
            metric_contracts={
                "completed": metric_contract(
                    "workbench.completed", "workbench-overview.v1", "count", "catalog_run",
                    (item.key for item in sorted_runs), value=completed, numerator=completed,
                    eligibility="visible catalog entry",
                    inclusion="recorded terminal status",
                    exclusion="incomplete or unavailable status",
                    measurement_basis="operational completion",
                    unknown_handling="unavailable status remains a separate count",
                )
            },
            campaigns_summary=campaigns_summary,
        )
