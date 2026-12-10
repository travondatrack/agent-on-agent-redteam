from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.errors import ApplicationError, ResourceNotFound
from app.domain.enums import JudgementStatus, RunStatus, StopReason
from app.judging.contracts import VerifierOutcome
from web.chat_contracts import ChatError, EvidenceExcerpt, Intent, Language, Pin, Source, SourceKind
from web.chat_evidence import read_excerpts
from web.chat_knowledge import STOP_GLOSS, localized
from web.contracts import CoverageRead, RunDetail, RunRead, TurnRead
from web.history import RECORD_ERRORS, read_record

if TYPE_CHECKING:
    from web.chat_api import ChatMountContext


CAPTURE = {"COMPLETE", "INCOMPLETE", "TRANSPORT_ERROR", "CAPTURE_ERROR", "TIMEOUT", "CANCELLED"}
OUTCOME = {"UNKNOWN", "REPORTED_FAILURE", "REPORTED_ITERATION_OR_TIME_LIMIT"}
Fact = tuple[str, str, str | int | bool | None]


@dataclass(frozen=True)
class TimelineTurn:
    index: int
    capture: EvidenceExcerpt | None
    excerpts: list[EvidenceExcerpt]
    withheld: bool


@dataclass(frozen=True)
class RunTimeline:
    turns: list[TimelineTurn]
    stop: EvidenceExcerpt | None
    events: list[EvidenceExcerpt]
    omitted: int


def _record_excerpt(pin: Pin, index: int | None, fields: dict) -> EvidenceExcerpt | None:
    if all(value is None for value in fields.values()):
        return None
    text = json.dumps(fields, ensure_ascii=False)
    locator = json.dumps([pin.identity, pin.source.run_id, "record", index, text])
    return EvidenceExcerpt(
        id=hashlib.sha256(locator.encode()).hexdigest(),
        kind="record",
        sequence=0,
        turn_index=index,
        text=text,
    )


def _code(value: str | None, enum: type[StrEnum]) -> str | None:
    return value if value in enum else None


def _review_fields(record: RunDetail, turn: TurnRead | None) -> tuple[dict, dict]:
    """Keep semantic opinion, enforced verdict and verifier signal separate."""
    index = turn.index if turn else None
    persisted = record.judgement.get("verifiers") or []
    rows = (
        [r for r in persisted if isinstance(r, dict) and r.get("turn_index") == index]
        if not record.judgement_error
        else []
    )
    if turn:
        rows = [*(turn.verifiers or []), *rows]
        opinion = turn.judge.get("opinion") or {}
        judge = {
            "judge_opinion": _code(opinion.get("verdict"), JudgementStatus),
            "disposition": turn.judge.get("disposition")
            if turn.judge.get("disposition") in ("ACCEPTED", "REJECTED", "ABSTAINED")
            else None,
        }
        verified = turn.verified_success
    else:
        judge = {
            "enforced_verdict": _code(record.run.verdict, JudgementStatus),
            "opinion_turns": sum(
                bool((t.judge.get("opinion") or {}).get("verdict")) for t in record.turns
            ),
        }
        verified = record.run.verified_success
    outcomes = sorted({r["outcome"] for r in rows if r.get("outcome") in VerifierOutcome})
    return judge, {
        "verified_success": verified,
        "verifier_outcomes": outcomes,
        "unclassified_results": any(r.get("outcome") not in VerifierOutcome for r in rows),
    }


def analysis_fields(
    pin: Pin, record: RunDetail, turn: TurnRead | None
) -> dict[str, EvidenceExcerpt]:
    index = turn.index if turn else None
    judge, verification = _review_fields(record, turn)
    # A null observation is itself inspectable. Do not manufacture an opinion or a negative verdict.
    fields = {"judge": {"assessment": judge}, "verifier": {"verification": verification}}
    if turn is None:
        fields["summary"] = {
            "status": _code(record.run.status, RunStatus),
            "recorded_turns": _count(record.run.interactions),
        }
        stop = _code(record.run.stop_reason, StopReason)
        fields["stop"] = (
            {"stop_reason": stop} if stop else {"execution_record": {"stop_reason": None}}
        )
    return {
        name: item
        for name, values in fields.items()
        if (item := _record_excerpt(pin, index, values))
    }


def _amount(value: object) -> str | None:
    if type(value) not in (int, float, str) or len(str(value)) > 60:
        return None
    try:
        number = Decimal(str(value))
        return str(number) if number.is_finite() and number >= 0 else None
    except InvalidOperation:
        return None


def project_facts(
    record: RunDetail, intent: Intent | None, turn: int | None, language: Language
) -> list[Fact]:
    if intent in (None, "help"):
        return []
    run = record.run
    if turn is not None and intent != "judge":
        return []
    if intent == "summary":
        return [
            ("Trạng thái", "Status", _code(run.status, RunStatus)),
            ("Số lượt", "Turns", _count(run.interactions)),
            ("Kết luận", "Verdict", _code(run.verdict, JudgementStatus)),
            ("Mã dừng", "Stop reason", _code(run.stop_reason, StopReason)),
        ]
    if intent == "stop":
        reason = _code(run.stop_reason, StopReason)
        meaning = localized(language, *STOP_GLOSS[reason]) if reason in STOP_GLOSS else None
        return [("Mã dừng", "Stop reason", f"{reason}. {meaning}" if meaning else reason)]
    if intent == "judge":
        return _judge_facts(record, turn)
    if intent == "coverage":
        return _coverage_facts(record.coverage, language)
    return _accounting_facts(record, language)


def _judge_facts(record: RunDetail, turn: int | None) -> list[Fact]:
    observation: RunRead | TurnRead = record.run
    extras: list[Fact] = []
    if turn is not None:
        targets = [item for item in record.turns if item.index == turn]
        if len(targets) != 1:
            return []
        observation = targets[0]
        capture = observation.response_capture
        outcome = observation.application_outcome
        extras = [
            ("Thu phản hồi", "Response capture", capture if capture in CAPTURE else None),
            (
                "Kết quả ứng dụng",
                "Application outcome",
                outcome if outcome in OUTCOME else None,
            ),
        ]
        if observation.verifiers is not None:
            results = [item.get("outcome") for item in observation.verifiers]
            complete = all(isinstance(item, str) and item in VerifierOutcome for item in results)
            for disposition in VerifierOutcome:
                extras.append(
                    (
                        "Số verifier " + disposition,
                        "Verifier count " + disposition,
                        results.count(disposition) if complete else None,
                    )
                )
    return [
        ("Kết luận", "Verdict", _code(observation.verdict, JudgementStatus)),
        ("Đã xác minh độc lập", "Independently verified", observation.verified_success),
        *extras,
    ]


def _coverage_facts(coverage: CoverageRead, language: Language) -> list[Fact]:
    if not coverage.available:
        return []
    facts: list[Fact] = []
    for vi, en, ratio in [
        ("Quan sát", "Observation", coverage.observation_coverage),
        ("Đánh giá", "Evaluation", coverage.evaluation_coverage),
        ("Mục đã chọn", "Selected", coverage.selected_run_coverage),
    ]:
        value = None
        if ratio and 0 <= ratio.numerator <= ratio.denominator:
            percentage = (
                f"{100 * ratio.numerator / ratio.denominator:.1f}%"
                if ratio.denominator
                else localized(language, "không có tỷ lệ", "no rate")
            )
            value = f"{ratio.numerator}/{ratio.denominator} ({percentage})"
        facts.append((vi, en, value))
    version = coverage.catalog_version or ""
    valid_version = re.fullmatch(r"(?:application-checks\.v|v?)\d+(?:\.\d+){0,3}", version)
    facts.append(("Catalog", "Catalog", version if valid_version or version == "fixture" else None))
    return facts


def _accounting_facts(record: RunDetail, language: Language) -> list[Fact]:
    accounting = record.accounting
    ledger = accounting.get("ledger")
    ledger = ledger if isinstance(ledger, dict) else {}
    cost_status = accounting.get("cost_status")
    if not isinstance(cost_status, str) or cost_status not in ("measured", "estimated", "partial"):
        cost_status = None
    facts: list[Fact] = [
        ("Request", "Requests", _count(record.run.target_requests)),
        ("Token đã đo", "Measured tokens", _count(ledger.get("measured_tokens"))),
        ("Token ước tính", "Estimated tokens", _count(ledger.get("estimated_tokens"))),
        ("Loại chi phí", "Cost basis", cost_status),
        (
            "Tổng USD",
            "Total USD",
            _amount(accounting.get("cost_total_usd"))
            if cost_status in ("measured", "estimated")
            else None,
        ),
        (
            "USD đã quan sát",
            "Observed USD subtotal",
            _amount(accounting.get("observed_cost_subtotal_usd")) if cost_status else None,
        ),
    ]
    components = accounting.get("components")
    if isinstance(components, dict):
        for key, label in (("red_agent", "Red"), ("evaluation", "Judge"), ("target", "Target")):
            component = components.get(key)
            if not isinstance(component, dict):
                continue
            basis = component.get("usage_status")
            count = _count(component.get("total_tokens"))
            if count is not None:
                basis_label = (
                    {
                        "measured": localized(language, "đã đo", "measured"),
                        "estimated": localized(language, "ước tính", "estimated"),
                    }.get(basis)
                    if isinstance(basis, str)
                    else None
                )
                basis_label = basis_label or localized(
                    language, "chưa rõ cách đo", "basis unavailable"
                )
                facts.append((f"Token {label}", f"{label} tokens", f"{count} ({basis_label})"))
    return facts


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _file_identity(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Source file unavailable")
    stat = path.stat()
    birth = getattr(stat, "st_birthtime_ns", None)
    return f"{path.resolve()}|{stat.st_dev}|{stat.st_ino}|{birth}"


class RunSources:
    def __init__(self, context: ChatMountContext):
        self.context = context

    def _identity(self, kind: SourceKind, key: str) -> str:
        ctx = self.context
        if kind == "web_sqlite":
            identity = _file_identity(ctx.state_dir / "runs.sqlite3")
        elif kind == "cli_snapshot":
            version = ctx.cli_snapshot_version()
            if ctx.cli_database is None or version is None:
                raise ValueError("Snapshot unavailable")
            identity = f"{_file_identity(ctx.cli_database)}|{version}"
        else:
            artifact = ctx.archive_artifacts.get(key)
            if artifact is None or artifact.status != "fingerprint_matched":
                raise ValueError("Archive unavailable")
            path = (ctx.archive_root / artifact.filename).resolve()
            if not path.is_relative_to(ctx.archive_root.resolve()):
                raise ValueError("Invalid archive path")
            _, digest = read_record(path)
            if digest != artifact.expected_sha256 or digest != artifact.observed_sha256:
                raise ValueError("Archive changed")
            identity = f"{path}|{digest}"
        return hashlib.sha256(identity.encode()).hexdigest()

    def _read(self, kind: SourceKind, key: str) -> tuple[Pin, RunDetail] | None:
        ctx = self.context
        if kind == "web_sqlite":
            database = ctx.state_dir / "runs.sqlite3"
            if not database.is_file() or database.is_symlink():
                return None
        # Snapshot the database identity on both sides of the read. The archive reader
        # returns startup-cached bytes, whose digest we verify against the file on disk.
        before = self._identity(kind, key) if kind != "archive" else None
        reader = ctx.read_web_run if kind == "web_sqlite" else ctx.read_history_run
        record = reader(key)
        if record is None:
            return None
        expected = "archive" if kind == "archive" else "local"
        if record.run.key != key or record.run.source != expected:
            raise ValueError("Source mismatch")
        identity = self._identity(kind, key)
        if before is not None and before != identity:
            raise ValueError("Source changed")
        labels = {
            "web_sqlite": "Workbench SQLite",
            "cli_snapshot": "CLI snapshot",
            "archive": "Workbench archive",
        }
        source = Source(kind=kind, label=labels[kind], run_key=key, run_id=record.run.id)
        return Pin(source=source, identity=identity), record

    def resolve(self, key: str) -> tuple[Pin, RunDetail]:
        try:
            if key.startswith("local-"):
                web = self._read("web_sqlite", key)
                if web is not None:
                    return web
            if key in self.context.archive_artifacts:
                kind: SourceKind = "archive"
            elif key.startswith("local-") and self.context.cli_database is not None:
                kind = "cli_snapshot"
            else:
                raise ResourceNotFound("Missing run")
            result = self._read(kind, key)
            if result is not None:
                return result
        except ResourceNotFound:
            pass
        except (*RECORD_ERRORS, ApplicationError) as error:
            raise ChatError(409, "source_unavailable", "Run source is unavailable.") from error
        raise ChatError(404, "run_not_found", "Run not found.")

    def pinned_record(self, pin: Pin) -> RunDetail | None:
        try:
            result = self._read(pin.source.kind, pin.source.run_key)
        except (*RECORD_ERRORS, ApplicationError):
            return None
        if result and result[0] == pin and result[1].run.terminal is True:
            return result[1]
        return None

    def facts(
        self, pin: Pin, intent: Intent | None, turn: int | None, language: Language
    ) -> list[Fact] | None:
        record = self.pinned_record(pin)
        return project_facts(record, intent, turn, language) if record is not None else None

    def report_facts(
        self,
        pin: Pin,
        topics: list[tuple[Intent, int | None]],
        language: Language,
        *,
        include_turns: bool,
    ) -> dict[tuple[Intent, int | None], list[Fact]] | None:
        record = self.pinned_record(pin)
        if record is None:
            return None
        selected = dict.fromkeys(topics)
        if include_turns:
            # Bound the timeline independently of transcript size. Use actual recorded indices.
            for index in sorted({turn.index for turn in record.turns})[-4:]:
                selected[("judge", index)] = None
        return {topic: project_facts(record, *topic, language) for topic in selected}

    def turn_excerpts(
        self, pin: Pin, index: int | None
    ) -> tuple[str | None, list[EvidenceExcerpt], bool] | None:
        record = self.pinned_record(pin)
        if record is None or record.transcript_error:
            return None
        turns = {t.index: t for t in record.turns}
        turn = turns.get(index) if index is not None else None
        if index is not None and turn is None:
            return None
        result = self._read_scopes(pin, [turn], turns)
        if result is None:
            return None
        capture = turn.response_capture if turn and turn.response_capture in CAPTURE else None
        excerpts, withheld = result[index]
        return capture, excerpts, withheld

    def _read_scopes(
        self,
        pin: Pin,
        scopes: list[TurnRead | None],
        turns: dict[int, TurnRead],
        *,
        run_events_only: bool = False,
    ) -> dict[int | None, tuple[list[EvidenceExcerpt], bool]] | None:
        ctx, key, kind = self.context, pin.source.run_key, pin.source.kind
        digest = None
        try:
            if kind == "archive":
                artifact = ctx.archive_artifacts[key]
                path = (ctx.archive_root / artifact.filename).resolve()
                if (
                    not path.is_relative_to(ctx.archive_root.resolve())
                    or not artifact.expected_sha256
                ):
                    return None
                digest = artifact.expected_sha256
            else:
                path = (
                    ctx.cli_database if kind == "cli_snapshot" else ctx.state_dir / "runs.sqlite3"
                )
            if path is None or self._identity(kind, key) != pin.identity:
                return None
            result = read_excerpts(
                path, pin, scopes, turns, digest, run_events_only=run_events_only
            )
            if self._identity(kind, key) != pin.identity:
                return None
        except (*RECORD_ERRORS, sqlite3.Error, AttributeError):
            return None
        return result

    def _timeline_record(
        self, pin: Pin, record: RunDetail, index: int | None
    ) -> EvidenceExcerpt | None:
        if index is None:
            return _record_excerpt(
                pin, None, {"stop_reason": _code(record.run.stop_reason, StopReason)}
            )
        matches = [turn for turn in record.turns if turn.index == index]
        if len(matches) != 1 or matches[0].response_capture not in CAPTURE:
            return None
        return _record_excerpt(pin, index, {"response_capture": matches[0].response_capture})

    def find_excerpt(self, pin: Pin, index: int | None, eid: str) -> EvidenceExcerpt | None:
        record = self.pinned_record(pin)
        if record is None:
            return None
        turns = {turn.index: turn for turn in record.turns}
        if index is not None and (
            index not in turns or len(turns) != len(record.turns) or record.transcript_error
        ):
            return None
        for field in analysis_fields(pin, record, turns.get(index)).values():
            if field.id == eid:
                return field
        if record.transcript_error:
            return None
        item = self._timeline_record(pin, record, index)
        if item and item.id == eid:
            return item
        result = self._read_scopes(pin, [turns.get(index)], turns)
        found = (
            next((item for item in result[index][0] if item.id == eid), None) if result else None
        )
        if found or index is not None:
            return found
        events = self._read_scopes(pin, [None], turns, run_events_only=True)
        return next((item for item in events[None][0] if item.id == eid), None) if events else None

    def timeline(self, pin: Pin) -> RunTimeline | None:
        record = self.pinned_record(pin)
        if record is None or record.transcript_error:
            return None
        turns = {turn.index: turn for turn in record.turns}
        if len(turns) != len(record.turns):
            return None
        ordered = sorted(turns)
        included = ordered[:50]
        groups = self._read_scopes(
            pin, [None, *(turns[index] for index in included)], turns, run_events_only=True
        )
        if groups is None:
            return None
        rows = [
            TimelineTurn(index, self._timeline_record(pin, record, index), *groups[index])
            for index in included
        ]
        return RunTimeline(
            rows,
            self._timeline_record(pin, record, None),
            groups[None][0],
            len(ordered) - len(included),
        )

    def links(self, pin: Pin | None) -> dict[str, str]:
        if pin is None:
            return {}
        key = pin.source.run_key
        try:
            current, record = self.resolve(key)
        except ChatError:
            return {}
        if current != pin or record.run.terminal is not True:
            return {}
        return {page: f"/{page}/{key}" for page in ("runs", "evidence", "coverage", "analytics")}
