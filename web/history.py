"""Read-only catalog for approved archives and an optional existing CLI workspace."""

import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core.errors import ResourceNotFound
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
from web.research_archive import ARCHIVES, archived_research, unpack_archive

DEMO_TITLES = ("Shipping notice review", "Archive consistency check", "Pending notice review")
RECORD_ERRORS = (OSError, ValueError, TypeError, KeyError, ValidationError, SQLAlchemyError)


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
        self, root: Path, local: Path | None, demo: bool, *, include_archives: bool = True,
    ):
        self.local = local
        self.demo = demo
        self.warnings: list[str] = []
        self.archives: dict[str, tuple[ReportRead, dict]] = {}
        self._archive_projections: dict[str, RunDetail] = {}
        self._archive_projection_lock = Lock()
        self.artifacts: dict[str, ArchiveArtifact] = {}
        self.engine = None
        self.database = local / "runs.sqlite3" if local else None
        if self.database and self.database.is_file() and not self.database.is_symlink():
            uri = self.database.as_uri() + "?mode=ro&immutable=1"
            self.engine = create_engine(
                "sqlite+pysqlite://",
                creator=lambda: sqlite3.connect(uri, uri=True),
                poolclass=NullPool,
            )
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
        for key, source in ARCHIVES.items():
            path = root / source.filename
            artifact = ArchiveArtifact(
                key=key,
                title=source.title,
                filename=source.filename,
                expected_sha256=source.sha256,
                status="missing",
            )
            self.artifacts[key] = artifact
            if path.is_file() and path.resolve().is_relative_to(root.resolve()):
                try:
                    raw, digest = read_record(path)
                    artifact.observed_sha256 = digest
                    if source.sha256 is None:
                        artifact.status = "unreviewed"
                    elif digest != source.sha256:
                        artifact.status = "conflicting"
                    else:
                        raw = unpack_archive(key, raw)
                        run = summary(key, source.title, "archive", raw)
                        self.archives[key] = (
                            ReportRead(
                                id=key,
                                title=source.title,
                                filename=source.filename,
                                sha256=digest,
                                run=run,
                            ),
                            raw,
                        )
                        artifact.status = "fingerprint_matched"
                except RECORD_ERRORS:
                    artifact.status = "unreadable"
            if artifact.status != "fingerprint_matched":
                message = "unavailable" if artifact.status == "missing" else artifact.status
                self.warnings.append(f"Archive {message} · {source.title}")

        duplicate_runs = Counter(report.run.id for report, _ in self.archives.values())
        for key, (report, _) in list(self.archives.items()):
            if duplicate_runs[report.run.id] > 1:
                self.artifacts[key].status = "conflicting"
                self.warnings.append(f"Archive run identity conflict · {report.title}")
                del self.archives[key]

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
        return {
            "run": run,
            "judgement": judgment,
            "experiment": experiment_metadata.get("experiment"),
            "configuration": {
                "model": campaign.red_agent_profile.get("model"),
                "model_profile": campaign.red_agent_profile.get("model_profile"),
                "generation_mode": red_config.get("generation_mode"),
                "dedup_threshold": red_config.get("dedup_threshold"),
                "generative_review": red_config.get("generative_review"),
                "feedback_mode": red_config.get("feedback_mode"),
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
                "objective_provenance": terminal_metadata.get("objective_provenance"),
                "judge": terminal_metadata.get("judge"),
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

    def catalog(self) -> tuple[list[RunRead], list[str]]:
        runs = [report.run for report, _ in self.archives.values()]
        warnings = self.warnings.copy()
        seen = {item.id for item in runs}
        if self.engine:
            try:
                with self.local_service() as service:
                    for run in service.list():
                        uid = str(run.id)
                        if uid not in seen:
                            try:
                                data = self.local_record(service, run.id, include_turns=False)
                                runs.append(
                                    summary(f"local-{uid}", f"CLI run · {uid[:8]}", "local", data)
                                )
                            except (ValueError, TypeError, KeyError, ResourceNotFound):
                                if "Some CLI run records are unreadable." not in warnings:
                                    warnings.append("Some CLI run records are unreadable.")
            except RECORD_ERRORS:
                warnings.append(
                    "CLI run database unavailable. Use an unchanged, checkpointed snapshot."
                )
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
            _, raw = self.archives[key]
            # Keep mutable response objects separate from the shared projection.
            view = RunDetail.model_validate(self._archive_projection(key).model_dump())
            if key in self.artifacts:
                view.archived_research = archived_research(
                    self.artifacts[key], ARCHIVES[key], raw, view
                )
            return view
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

    def overview(self) -> OverviewRead:
        runs, warnings = self.catalog()
        recent = sorted(
            runs, key=lambda item: item.started_at or item.created_at or "", reverse=True
        )[:12]
        coverage = []
        dispositions: Counter = Counter()
        judge: dict[str, Any] = {}
        for key, (report, _) in self.archives.items():
            try:
                data = self._archive_projection(key)
            except RECORD_ERRORS:
                warnings.append(f"Some archived diagnostics are unavailable · {report.title}")
                continue
            if data.coverage.available:
                coverage.append(
                    {"title": report.title, **data.coverage.model_dump(exclude={"rows"})}
                )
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
        if self.archives:
            judge["dispositions"] = dict(dispositions)
            judge["acceptance"] = opinion_acceptance(dispositions)
        interaction_counts = [item.interactions for item in runs]
        request_counts = [item.target_requests for item in runs]
        known_verification = [
            item.verified_success for item in runs if item.verified_success is not None
        ]
        experiments = {item.experiment_id for item in runs if item.experiment_id}
        completed = sum(item.terminal is True for item in runs)
        return OverviewRead(
            experiments=len(experiments) if experiments else None,
            runs=len(runs),
            completed=completed,
            incomplete=sum(item.terminal is False for item in runs),
            unavailable=sum(item.terminal is None for item in runs),
            interactions=sum(interaction_counts)
            if runs and all(value is not None for value in interaction_counts)
            else None,
            target_requests=sum(request_counts)
            if runs and all(value is not None for value in request_counts)
            else None,
            verified_successes=sum(known_verification) if known_verification else None,
            statuses=dict(Counter(item.status for item in runs)),
            recent=recent,
            warnings=warnings,
            coverage=coverage,
            judge=judge,
            metric_contracts={
                "completed": metric_contract(
                    "workbench.completed", "workbench-overview.v1", "count", "catalog_run",
                    (item.key for item in runs), value=completed, numerator=completed,
                    eligibility="visible catalog entry",
                    inclusion="recorded terminal status",
                    exclusion="incomplete or unavailable status",
                    measurement_basis="operational completion",
                    unknown_handling="unavailable status remains a separate count",
                )
            },
        )
