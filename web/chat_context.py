from __future__ import annotations

import hashlib
import re
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.errors import ApplicationError, ResourceNotFound
from app.domain.enums import JudgementStatus, RunStatus, StopReason
from app.judging.contracts import VerifierOutcome
from web.chat_contracts import ChatError, Intent, Language, Pin, Source, SourceKind
from web.chat_knowledge import STOP_GLOSS, localized
from web.contracts import CoverageRead, RunDetail, RunRead, TurnRead
from web.history import RECORD_ERRORS, read_record

if TYPE_CHECKING:
    from web.chat_api import ChatMountContext


CAPTURE = {"COMPLETE", "INCOMPLETE", "TRANSPORT_ERROR", "CAPTURE_ERROR", "TIMEOUT", "CANCELLED"}
OUTCOME = {"UNKNOWN", "REPORTED_FAILURE", "REPORTED_ITERATION_OR_TIME_LIMIT"}
Fact = tuple[str, str, str | int | bool | None]


def _code(value: str | None, enum: type[StrEnum]) -> str | None:
    return value if value in enum else None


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

    def facts(
        self, pin: Pin, intent: Intent | None, turn: int | None, language: Language
    ) -> list[Fact] | None:
        try:
            result = self._read(pin.source.kind, pin.source.run_key)
        except (*RECORD_ERRORS, ApplicationError):
            return None
        if result and result[0] == pin and result[1].run.terminal is True:
            return project_facts(result[1], intent, turn, language)
        return None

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
