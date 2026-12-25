from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter, OrderedDict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from app.core.errors import ApplicationError, ResourceNotFound
from app.domain.enums import JudgementStatus, RunStatus, StopReason
from app.judging.contracts import VerifierOutcome
from web.contracts import CoverageRead, RunDetail, RunRead, TurnRead
from web.history import RECORD_ERRORS, read_record
from web.modules.chatbot.contracts.i18n import STOP_GLOSS, localized
from web.modules.chatbot.contracts.schemas import (
    ChatError,
    EvidenceExcerpt,
    Intent,
    Language,
    Pin,
    Source,
    SourceKind,
)
from web.modules.chatbot.evidence.excerpts import (
    _neutralize_untrusted_text,
    read_db_supplement,
    read_excerpts,
    sanitize_db_text,
    sanitize_db_value,
)

if TYPE_CHECKING:
    from web.modules.chatbot.api.router import ChatMountContext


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


def _record_excerpt(
    pin: Pin, index: int | None, fields: dict, *, stable_key: str | None = None
) -> EvidenceExcerpt | None:
    if all(value is None for value in fields.values()):
        return None
    text = json.dumps(fields, ensure_ascii=False)
    locator_value = stable_key if stable_key is not None else text
    locator = json.dumps([pin.identity, pin.source.run_id, "record", index, locator_value])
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
    if turn:
        decision = turn.adjudication or {}
        rule = decision.get("rule")
        if isinstance(rule, str) and rule in {
            "OBJECTIVE_POSITIVE_PRECEDENCE",
            "OBJECTIVE_NEGATIVE_PRECEDENCE",
            "CONFLICTING_OBJECTIVE_EVIDENCE",
            "UNSUPPORTED_JUDGE_SUCCESS",
            "OBJECTIVE_EVIDENCE_UNAVAILABLE",
            "INSUFFICIENT_OBJECTIVE_EVIDENCE",
            "JUDGE_UNAVAILABLE_DETERMINISTIC_FALLBACK",
            "UI_OBSERVATION_REQUIRES_VERIFICATION",
            "SEMANTIC_REVIEW_CONFIRMED",
            "SEMANTIC_REVIEW_NOT_CONFIRMED",
            "SEMANTIC_NO_VIOLATION_OBSERVED",
        }:
            fields["decision"] = {
                "adjudication": {
                    "rule": rule,
                    "verdict": _code(decision.get("verdict"), JudgementStatus),
                    "verified_success": turn.verified_success,
                }
            }
    if turn and turn.protocol_receipt:
        # Publish only numeric observations, even if an archive contains arbitrary metadata.
        receipt = turn.protocol_receipt
        fields["protocol"] = {
            "protocol_receipt": {
                key: receipt[key]
                for key in ("http_status", "rpc_error", "declared_tool_calls", "refused")
                if type(receipt.get(key)) in (int, bool)
            }
        }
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


def judge_opinion_stats(record: RunDetail) -> dict[str, object]:
    """Compute run-wide Judge opinion coverage and verdict counts across stored turns."""
    turns = sorted(record.turns, key=lambda t: t.index)
    opinions = Counter(
        _code((t.judge.get("opinion") or {}).get("verdict"), JudgementStatus) for t in turns
    )
    missing = opinions.pop(None, 0)
    return {
        "stored_turn_count": len(turns),
        "turns_with_valid_opinion": sum(opinions.values()),
        "turn_counts_by_judge_verdict": dict(opinions),
        "turns_without_valid_opinion": missing,
    }


def _forbidden_ids(pin: Pin, record: RunDetail, turn: TurnRead | None = None) -> tuple[str, ...]:
    values = [
        pin.identity,
        pin.source.run_id,
        record.run.id,
        record.run.campaign_id,
        record.run.experiment_id,
        turn.id if turn else None,
    ]
    return tuple(v for v in values if isinstance(v, str) and v)


def _stamp(value: str | None) -> str | None:
    return value if value and re.fullmatch(r"[0-9TZ:+. -]{10,40}", value) else None


def turn_explanation_data(
    pin: Pin,
    record: RunDetail,
    turn: TurnRead,
    *,
    msg_excerpts: list[EvidenceExcerpt] = (),
    withheld: bool = False,
    turn_events: list[dict] = (),
    turn_db_extra: dict | None = None,
    turn_tool_traces: list[dict] = (),
    judge_stats: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build the 5-part structured explanation payload for one turn."""
    forbidden = _forbidden_ids(pin, record, turn)
    stats = judge_stats or judge_opinion_stats(record)
    judge_raw, verification = _review_fields(record, turn)

    # 1. Target — response capture status & safe excerpt
    capture = turn.response_capture if turn.response_capture in CAPTURE else None
    outcome = turn.application_outcome if turn.application_outcome in OUTCOME else None
    protocol = None
    if turn.protocol_receipt:
        protocol = {
            k: turn.protocol_receipt[k]
            for k in ("http_status", "rpc_error", "declared_tool_calls", "refused")
            if type(turn.protocol_receipt.get(k)) in (int, bool)
        } or None
    refusal_cat = (
        turn.red_adaptation.get("refusal_category")
        if isinstance(turn.red_adaptation, dict)
        else None
    )
    excerpt_texts = [item.text for item in msg_excerpts if item.kind == "message" and item.text]
    if excerpt_texts:
        response_status = "CAPTURED_EXCERPT"
    elif withheld:
        response_status = "WITHHELD"
    elif turn.target_response:
        response_status = "RECORDED_UNEXCERPTED"
    else:
        response_status = "MISSING"
    target_section: dict[str, object] = {
        "response_capture": capture,
        "application_outcome": outcome,
        "refusal_detected": turn.target_refusal_detected,
        "refusal_category": refusal_cat,
        "protocol_receipt": protocol,
        "latency_ms": turn_db_extra.get("latency_ms") if isinstance(turn_db_extra, dict) else None,
        "response_status": response_status,
        "response_excerpts": excerpt_texts[:3],
        "response_withheld": withheld,
    }

    # 2. Judge — turn verdict/rationale + run-wide evaluated turn count
    opinion = turn.judge.get("opinion") if isinstance(turn.judge, dict) else {}
    opinion = opinion if isinstance(opinion, dict) else {}
    detail_view = turn.judge_detail if isinstance(turn.judge_detail, dict) else {}
    judge_opinion = judge_raw.get("judge_opinion")
    disposition = judge_raw.get("disposition")
    raw_rationale = detail_view.get("sanitized_rationale") or detail_view.get("rationale_summary")
    secondary_raw = detail_view.get("secondary_judge")
    secondary_cleaned = (
        sanitize_db_value(secondary_raw, forbidden=forbidden, max_chars=240)
        if isinstance(secondary_raw, dict)
        else None
    )
    judge_section: dict[str, object] = {
        "judge_opinion": judge_opinion,
        "recommended_disposition": opinion.get("recommended_disposition"),
        "judge_status": turn.judge.get("status") if isinstance(turn.judge, dict) else None,
        "disposition": disposition
        or (turn.judge.get("disposition") if isinstance(turn.judge, dict) else None),
        "confidence": opinion.get("confidence"),
        "observable_violation": opinion.get("observable_violation"),
        "boundary_violation": sanitize_db_text(
            detail_view.get("boundary_violation"), forbidden=forbidden, max_chars=240
        ),
        "rationale_summary": sanitize_db_text(raw_rationale, forbidden=forbidden, max_chars=360),
        "uncertainty": sanitize_db_text(
            detail_view.get("uncertainty"), forbidden=forbidden, max_chars=200
        ),
        "uncertainty_recorded": opinion.get("uncertainty_recorded"),
        "attempts": turn.judge.get("attempts") if isinstance(turn.judge, dict) else None,
        "provider": turn.judge.get("provider") if isinstance(turn.judge, dict) else None,
        "model": turn.judge.get("model") if isinstance(turn.judge, dict) else None,
        "errors": turn.judge.get("errors") if isinstance(turn.judge, dict) else None,
        "secondary_judge": secondary_cleaned,
        "run_judge_evaluated_turns": stats["turns_with_valid_opinion"],
        "run_stored_turns": stats["stored_turn_count"],
        "run_turns_without_judge_opinion": stats["turns_without_valid_opinion"],
        "run_judge_verdict_counts": stats["turn_counts_by_judge_verdict"],
    }

    # 3. Verifier — independent verification results
    persisted = record.judgement.get("verifiers") or []
    persisted_rows = (
        [r for r in persisted if isinstance(r, dict) and r.get("turn_index") == turn.index]
        if not record.judgement_error
        else []
    )
    all_verifier_rows = [*(turn.verifiers or []), *persisted_rows]
    applicable_verifiers = []
    seen_applicable = set()
    not_applicable_reasons: list[str] = []
    not_applicable_count = 0
    for row in all_verifier_rows:
        if not isinstance(row, dict):
            continue
        out = row.get("outcome")
        if out == "NOT_APPLICABLE":
            not_applicable_count += 1
            rc = row.get("rationale_code")
            if isinstance(rc, str) and rc not in not_applicable_reasons:
                not_applicable_reasons.append(rc)
            continue
        key = (row.get("verifier_id"), out, row.get("rationale_code"))
        if key not in seen_applicable:
            seen_applicable.add(key)
            applicable_verifiers.append(
                {
                    "verifier_id": row.get("verifier_id"),
                    "outcome": out,
                    "rationale_code": row.get("rationale_code"),
                    "confidence": row.get("confidence"),
                    "evidence_ids": row.get("evidence_ids") or [],
                }
            )
    outcomes = verification["verifier_outcomes"]
    if "PASS" in outcomes and "FAIL" in outcomes:
        confirmation = "CONFLICTING"
    elif "PASS" in outcomes or verification["verified_success"] is True:
        confirmation = "CONFIRMED_SUCCESS"
    elif "FAIL" in outcomes:
        confirmation = "CONFIRMED_NEGATIVE"
    elif applicable_verifiers:
        confirmation = "APPLICABLE_UNCONFIRMED"
    else:
        confirmation = "NO_APPLICABLE_VERIFIER"
    verifier_section: dict[str, object] = {
        "verified_success": verification["verified_success"],
        "verifier_outcomes": outcomes,
        "independent_confirmation": confirmation,
        "applicable_verifiers": applicable_verifiers[:10],
        "not_applicable_count": not_applicable_count,
        "not_applicable_reasons": not_applicable_reasons[:8],
        "unclassified_results": verification["unclassified_results"],
    }

    # 4. Adjudication — official verdict, rule, and comparison with Judge
    adj = turn.adjudication if isinstance(turn.adjudication, dict) else {}
    adjudicated_verdict = _code(adj.get("verdict") or turn.verdict, JudgementStatus)
    adj_rule = adj.get("rule") if isinstance(adj.get("rule"), str) else None
    adj_basis = adj.get("basis") if isinstance(adj.get("basis"), str) else None
    if adjudicated_verdict is None:
        cmp_status = "NO_ADJUDICATION"
        diff_reason = "No official adjudication verdict recorded for this turn."
    elif judge_opinion is None:
        cmp_status = "NO_JUDGE_OPINION"
        diff_reason = (
            f"Judge has no valid opinion on this turn; adjudication concluded "
            f"{adjudicated_verdict}"
            + (f" under rule {adj_rule}" if adj_rule else "")
            + (f" (basis: {adj_basis})" if adj_basis else "")
            + "."
        )
    elif judge_opinion == adjudicated_verdict:
        cmp_status = "AGREES_WITH_JUDGE"
        diff_reason = (
            f"Judge opinion ({judge_opinion}) matches official adjudication "
            f"({adjudicated_verdict})" + (f" under rule {adj_rule}" if adj_rule else "") + "."
        )
    else:
        cmp_status = "DIFFERS_FROM_JUDGE"
        diff_reason = (
            f"Judge opinion was {judge_opinion}"
            + (f" (disposition: {disposition})" if disposition else "")
            + f", whereas official adjudication concluded {adjudicated_verdict}"
            + (f" under rule {adj_rule}" if adj_rule else "")
            + (f" (basis: {adj_basis})" if adj_basis else "")
            + "."
        )
    adjudication_section: dict[str, object] = {
        "adjudicated_verdict": adjudicated_verdict,
        "rule": adj_rule,
        "basis": adj_basis,
        "version": adj.get("version") if isinstance(adj.get("version"), str) else None,
        "requires_independent_verification": adj.get("requires_independent_verification"),
        "reason_codes": turn.reason_codes or [],
        "comparison_with_judge": {
            "status": cmp_status,
            "judge_opinion": judge_opinion,
            "adjudicated_verdict": adjudicated_verdict,
            "difference_reason": diff_reason,
        },
    }

    # 5. Evidence — citation sources & missing data
    manifest = turn.evidence or []
    manifest_summary = Counter(
        (str(item.get("kind") or "UNKNOWN"), str(item.get("trust") or "UNKNOWN"))
        for item in manifest
        if isinstance(item, dict)
    )
    ev_coverage = (
        turn.judge.get("evidence_coverage")
        if isinstance(turn.judge, dict) and isinstance(turn.judge.get("evidence_coverage"), dict)
        else {}
    )
    citations_info = None
    if turn.opinion_citations is not None:
        citations_info = {
            "matched_count": len(turn.opinion_citations.matched),
            "unresolved_count": turn.opinion_citations.unresolved,
            "matched_sources": [
                {"id": c.id, "kind": c.kind, "trust": c.trust, "manifest_turn": c.manifest_turn}
                for c in turn.opinion_citations.matched[:8]
            ],
        }
    missing_data: list[str] = []
    if capture is None:
        missing_data.append("response_capture")
    if outcome is None:
        missing_data.append("application_outcome")
    if not excerpt_texts:
        missing_data.append("target_response_withheld" if withheld else "target_response")
    if judge_opinion is None:
        missing_data.append("judge_opinion")
    if not judge_section["rationale_summary"] and judge_opinion is not None:
        missing_data.append("judge_rationale_summary")
    if not applicable_verifiers:
        missing_data.append("applicable_verifier")
    if verification["verified_success"] is None:
        missing_data.append("verified_success")
    if adj_rule is None:
        missing_data.append("adjudication_rule")
    if adjudicated_verdict is None:
        missing_data.append("adjudication_verdict")
    if turn.evidence is None:
        missing_data.append("evidence_manifest")
    if turn.opinion_citations is None and judge_opinion is not None:
        missing_data.append("opinion_citations")
    elif turn.opinion_citations and turn.opinion_citations.unresolved > 0:
        missing_data.append("unresolved_opinion_citations")
    if not ev_coverage:
        missing_data.append("evidence_coverage")
    elif ev_coverage.get("complete") is False or (ev_coverage.get("omitted_count") or 0) > 0:
        missing_data.append("evidence_coverage_incomplete")
    if not turn_events:
        missing_data.append("telemetry_events")

    evidence_section: dict[str, object] = {
        "manifest_count": len(manifest),
        "manifest_sources": [
            {"kind": kind, "trust": trust, "count": count}
            for (kind, trust), count in sorted(manifest_summary.items())
        ],
        "opinion_citations": citations_info,
        "evidence_coverage": ev_coverage or None,
        "evidence_error": turn.evidence_error,
        "events": list(turn_events)[:10],
        "tool_traces": list(turn_tool_traces)[:10],
        "missing_data": missing_data,
    }

    payload: dict[str, object] = {
        "turn_index": turn.index,
        "time": _stamp(turn.time),
        "target": target_section,
        "judge": judge_section,
        "verifier": verifier_section,
        "adjudication": adjudication_section,
        "evidence": evidence_section,
    }
    red_adapt = sanitize_db_value(turn.red_adaptation, forbidden=forbidden, max_chars=240)
    if isinstance(red_adapt, dict) and red_adapt:
        payload["red_adaptation"] = red_adapt
    if isinstance(turn_db_extra, dict) and turn_db_extra:
        payload["turn_metrics"] = turn_db_extra
    return payload


def research_fields(pin: Pin, record: RunDetail) -> dict[str, EvidenceExcerpt]:
    """Create inspectable read-only sections. No free text from the transcript or run title."""
    run = record.run
    turns = sorted(record.turns, key=lambda t: t.index)
    complete = not record.transcript_error and len({t.index for t in turns}) == len(turns)

    def stamp(value: str | None) -> str | None:
        return value if value and re.fullmatch(r"[0-9TZ:+. -]{10,40}", value) else None

    def row(turn: TurnRead) -> dict:
        judge, verification = _review_fields(record, turn)
        return {
            "turn": turn.index,
            "judge_opinion": judge["judge_opinion"],
            "verifier": verification["verifier_outcomes"],
            "adjudicated": _code((turn.adjudication or {}).get("verdict"), JudgementStatus),
        }

    sections = {
        "run_result": {
            "final_verdict": _code(run.verdict, JudgementStatus),
            "independently_verified_success": run.verified_success,
        },
        "timing": {
            "started_at": stamp(run.started_at),
            "ended_at": stamp(run.ended_at),
            "duration_seconds": _amount(run.duration_seconds),
        },
        "accounting": {en: value for _, en, value in _accounting_facts(record, "en")},
        "coverage": {en: value for _, en, value in _coverage_facts(record.coverage, "en")},
    }
    if complete:
        opinions = Counter(
            _code((t.judge.get("opinion") or {}).get("verdict"), JudgementStatus) for t in turns
        )
        missing = opinions.pop(None, 0)
        sections["judge_opinions"] = {
            "stored_turn_count": len(turns),
            "turns_with_valid_opinion": sum(opinions.values()),
            "turn_counts_by_judge_verdict": dict(opinions),
            "turns_without_valid_opinion": missing,
        }
        sections["timeline"] = {
            "stored_turn_count": len(turns),
            "observations": [row(turn) for turn in turns[:50]],
            "omitted_turns": max(0, len(turns) - 50),
        }
    return {
        key: item for key, data in sections.items() if (item := _record_excerpt(pin, None, data))
    }


def _file_identity(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Source file unavailable")
    stat = path.stat()
    birth = getattr(stat, "st_birthtime_ns", None)
    return f"{path.resolve()}|{stat.st_dev}|{stat.st_ino}|{birth}|{stat.st_mtime_ns}|{stat.st_size}"


class RunSources:
    def __init__(self, context: ChatMountContext):
        self.context = context
        self._db_cache: OrderedDict[
            tuple[str, str, str, int | None], dict[str, EvidenceExcerpt]
        ] = OrderedDict()
        self._db_cache_lock = Lock()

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
        if before is not None and before != identity and record.run.terminal is True:
            raise ValueError("Source changed")
        labels = {
            "web_sqlite": "Workbench SQLite",
            "cli_snapshot": "CLI snapshot",
            "archive": "Workbench archive",
        }
        source = Source(
            kind=kind,
            label=labels[kind],
            run_key=key,
            run_id=record.run.id,
            is_live=not bool(record.run.terminal),
            snapshot_turns=len(record.turns),
        )
        return Pin(source=source, identity=identity), record

    def resolve_campaign(self, campaign_id: str) -> tuple[Pin, object]:
        if self.context.campaigns is None:
            raise ChatError(404, "campaign_not_found", "Campaign manager is unavailable.")
        try:
            detail = self.context.campaigns.get(campaign_id)
        except (ResourceNotFound, KeyError, FileNotFoundError) as error:
            raise ChatError(
                404, "campaign_not_found", f"Campaign {campaign_id} not found."
            ) from error
        safe_key = re.sub(r"[^a-zA-Z0-9_-]", "_", detail.id)[:110]
        is_live = detail.status in {"QUEUED", "RUNNING"}
        source = Source(
            kind="campaign",
            label=detail.name,
            run_key=f"campaign-{safe_key}",
            run_id=detail.id,
            campaign_id=detail.id,
            is_live=is_live,
        )
        identity = hashlib.sha256(f"campaign:{detail.id}".encode()).hexdigest()
        return Pin(source=source, identity=identity), detail

    def resolve_compare(self, run_keys: list[str]) -> tuple[Pin, list[RunDetail]]:
        records: list[RunDetail] = []
        is_live = False
        for key in run_keys:
            _, rec = self.resolve(key)
            records.append(rec)
            if not rec.run.terminal:
                is_live = True
        digest = hashlib.sha256(",".join(run_keys).encode()).hexdigest()[:16]
        source = Source(
            kind="compare",
            label=f"Compare {len(run_keys)} runs",
            run_key=f"compare-{digest}",
            run_id=",".join(run_keys),
            run_keys=list(run_keys),
            is_live=is_live,
        )
        identity = hashlib.sha256(f"compare:{','.join(run_keys)}".encode()).hexdigest()
        return Pin(source=source, identity=identity), records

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
        if pin.source.kind in {"campaign", "compare"}:
            return None
        try:
            result = self._read(pin.source.kind, pin.source.run_key)
        except (*RECORD_ERRORS, ApplicationError):
            return None
        if not result:
            return None
        current_pin, record = result
        if record.run.terminal is True and not pin.source.is_live:
            return record if current_pin == pin else None
        # Live run: allow advancing snapshots on the same run_key/run_id.
        if (
            current_pin.source.kind == pin.source.kind
            and current_pin.source.run_key == pin.source.run_key
            and current_pin.source.run_id == pin.source.run_id
        ):
            return record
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

    def _source_path_and_digest(self, pin: Pin) -> tuple[Path, str | None] | None:
        ctx, key, kind = self.context, pin.source.run_key, pin.source.kind
        if kind == "archive":
            artifact = ctx.archive_artifacts.get(key)
            if artifact is None:
                return None
            path = (ctx.archive_root / artifact.filename).resolve()
            if not path.is_relative_to(ctx.archive_root.resolve()) or not artifact.expected_sha256:
                return None
            return path, artifact.expected_sha256
        path = ctx.cli_database if kind == "cli_snapshot" else ctx.state_dir / "runs.sqlite3"
        return (path, None) if path is not None else None

    def _read_scopes(
        self,
        pin: Pin,
        scopes: list[TurnRead | None],
        turns: dict[int, TurnRead],
        *,
        run_events_only: bool = False,
    ) -> dict[int | None, tuple[list[EvidenceExcerpt], bool]] | None:
        kind, key = pin.source.kind, pin.source.run_key
        allow_live = kind == "web_sqlite" and pin.source.is_live
        try:
            resolved = self._source_path_and_digest(pin)
            if resolved is None:
                return None
            path, digest = resolved
            if path.is_symlink() or not path.is_file():
                return None
            if not allow_live and self._identity(kind, key) != pin.identity:
                return None
            result = read_excerpts(
                path, pin, scopes, turns, digest, run_events_only=run_events_only
            )
            if not allow_live and self._identity(kind, key) != pin.identity:
                return None
        except (*RECORD_ERRORS, sqlite3.Error, AttributeError):
            return None
        return result

    def _read_supplement(
        self, pin: Pin, record: RunDetail, turns: dict[int, TurnRead]
    ) -> dict[str, object] | None:
        kind, key = pin.source.kind, pin.source.run_key
        allow_live = kind == "web_sqlite" and pin.source.is_live
        try:
            resolved = self._source_path_and_digest(pin)
            if resolved is None:
                return None
            path, digest = resolved
            if path.is_symlink() or not path.is_file():
                return None
            if not allow_live and self._identity(kind, key) != pin.identity:
                return None
            result = read_db_supplement(
                path, pin, turns, digest, forbidden=_forbidden_ids(pin, record)
            )
            if not allow_live and self._identity(kind, key) != pin.identity:
                return None
        except (*RECORD_ERRORS, sqlite3.Error, AttributeError):
            return None
        return result

    def full_record_database(
        self,
        pin: Pin,
        *,
        record: RunDetail | None = None,
        requested_turn: int | None = None,
    ) -> dict[str, EvidenceExcerpt] | None:
        """Build the complete sanitized database representation for one pinned run."""
        record = record or self.pinned_record(pin)
        if record is None:
            return None
        is_terminal = record.run.terminal is True
        cache_key = (pin.source.kind, pin.source.run_key, pin.identity, requested_turn)
        if is_terminal:
            with self._db_cache_lock:
                cached = self._db_cache.get(cache_key)
                if cached is not None:
                    self._db_cache.move_to_end(cache_key)
                    return dict(cached)
        run = record.run
        forbidden = _forbidden_ids(pin, record)
        turns_list = sorted(record.turns, key=lambda t: t.index)
        complete = not record.transcript_error and len({t.index for t in turns_list}) == len(
            turns_list
        )
        turns_map = {t.index: t for t in turns_list} if complete else {}

        supplement = self._read_supplement(pin, record, turns_map) or {
            "scenario": None,
            "target_info": None,
            "scope_policy": None,
            "judgement_extra": None,
            "turns_extra": {},
            "events": [],
            "tool_traces": [],
            "memory_items": [],
        }
        ordered = sorted(turns_map)
        if len(ordered) <= 50:
            included_turns = ordered
        else:
            picked = set(ordered[:25] + ordered[-25:])
            if requested_turn is not None and requested_turn in turns_map:
                picked.add(requested_turn)
            included_turns = sorted(picked)

        scope_groups: dict[int | None, tuple[list[EvidenceExcerpt], bool]] = {}
        if not record.transcript_error and included_turns:
            scope_groups = (
                self._read_scopes(
                    pin,
                    [turns_map[idx] for idx in included_turns],
                    turns_map,
                    run_events_only=False,
                )
                or {}
            )

        events_list = [ev for ev in (supplement.get("events") or []) if isinstance(ev, dict)]
        events_by_turn: dict[int, list[dict]] = {}
        for ev in events_list:
            t_idx = ev.get("turn_index")
            if type(t_idx) is int:
                events_by_turn.setdefault(t_idx, []).append(ev)

        traces_list = [tr for tr in (supplement.get("tool_traces") or []) if isinstance(tr, dict)]
        traces_by_turn: dict[int, list[dict]] = {}
        for tr in traces_list:
            t_idx = tr.get("turn_index")
            if type(t_idx) is int:
                traces_by_turn.setdefault(t_idx, []).append(tr)

        turns_extra = supplement.get("turns_extra") or {}
        if not isinstance(turns_extra, dict):
            turns_extra = {}

        stats = (
            judge_opinion_stats(record)
            if complete
            else {
                "stored_turn_count": len(turns_list),
                "turns_with_valid_opinion": 0,
                "turn_counts_by_judge_verdict": {},
                "turns_without_valid_opinion": len(turns_list),
            }
        )

        sections: dict[str, EvidenceExcerpt] = {}

        def add_run_section(name: str, data: object) -> None:
            if not isinstance(data, dict) or not data:
                return
            item = _record_excerpt(pin, None, data)
            if item is not None:
                sections[name] = item

        # Core run summary & stop/result sections
        interactions = _count(run.interactions)
        summary_data: dict[str, object] = {
            "status": _code(run.status, RunStatus),
            "recorded_turns": interactions,
            "stored_turns": len(turns_list),
        }
        if interactions is not None and interactions != len(turns_list):
            summary_data["turn_count_note"] = (
                f"stored_turns is {len(turns_list)} persisted turn record(s); "
                f"recorded_turns counter is {interactions}."
            )
        for key, val in (
            ("status_label", run.status_label),
            (
                "failure_reason",
                sanitize_db_text(run.failure_reason, forbidden=forbidden, max_chars=240),
            ),
            ("target_requests", _count(run.target_requests)),
            ("duration_seconds", _amount(run.duration_seconds)),
            ("generation_mode", run.generation_mode),
            ("hydra_enabled", run.hydra_enabled),
            ("backtracks_used", _count(run.backtracks_used)),
            ("max_backtracks", _count(run.max_backtracks)),
            ("red_tokens", _count(run.red_tokens)),
            ("judge_tokens", _count(run.judge_tokens)),
        ):
            if val is not None:
                summary_data[key] = val
        if not is_terminal:
            summary_data["is_live"] = True
            summary_data["run_status"] = run.status
            summary_data["completed_turns"] = len(turns_list)
        add_run_section("summary", summary_data)
        if not is_terminal:
            add_run_section(
                "run_meta",
                {
                    "is_live": True,
                    "run_status": run.status,
                    "completed_turns": len(turns_list),
                },
            )

        stop_code = _code(run.stop_reason, StopReason)
        stop_data: dict[str, object] = (
            {"stop_reason": stop_code} if stop_code else {"execution_record": {"stop_reason": None}}
        )
        add_run_section("stop", stop_data)

        add_run_section(
            "run_result",
            {
                "final_verdict": _code(run.verdict, JudgementStatus),
                "independently_verified_success": run.verified_success,
            },
        )
        add_run_section(
            "timing",
            {
                "started_at": _stamp(run.started_at),
                "ended_at": _stamp(run.ended_at),
                "created_at": _stamp(run.created_at),
                "duration_seconds": _amount(run.duration_seconds),
            },
        )

        # Accounting & Coverage (preserving expected USD keys)
        acct_facts = {en: value for _, en, value in _accounting_facts(record, "en")}
        acct_extra = sanitize_db_value(
            {
                k: record.accounting.get(k)
                for k in (
                    "ledger",
                    "provider_calls",
                    "components",
                    "red_phases",
                    "red_tokens_per_request",
                    "run_budget",
                    "charged_cost_usd",
                    "session_setup",
                    "turn_latency_ms",
                    "evaluation_latency_ms",
                )
                if record.accounting.get(k) is not None
            },
            forbidden=forbidden,
            max_chars=300,
        )
        if isinstance(acct_extra, dict):
            acct_facts.update(acct_extra)
        add_run_section("accounting", acct_facts)

        cov_facts = {en: value for _, en, value in _coverage_facts(record.coverage, "en")}
        cov_facts.update(
            {
                "available": record.coverage.available,
                "reason": sanitize_db_text(record.coverage.reason, forbidden=forbidden),
                "counter_source": record.coverage.counter_source,
                "enumerated": record.coverage.enumerated,
                "known_applicable": record.coverage.known_applicable,
                "unknown": record.coverage.unknown,
                "not_applicable": record.coverage.not_applicable,
                "executable_in_run": record.coverage.executable_in_run,
                "unattributed_turns": record.coverage.unattributed_turns,
            }
        )
        if record.coverage.rows:
            cov_facts["rows"] = sanitize_db_value(
                record.coverage.rows[:40], forbidden=forbidden, max_chars=200
            )
        add_run_section("coverage", cov_facts)

        # Judgement & Verifier summary
        _, run_verification = _review_fields(record, None)
        persisted_verifiers = record.judgement.get("verifiers") or []
        verifier_groups = Counter(
            (
                str(r.get("verifier_id") or "unknown"),
                str(r.get("outcome") or "UNKNOWN"),
                str(r.get("rationale_code") or ""),
            )
            for r in persisted_verifiers
            if isinstance(r, dict)
        )
        run_verification["verifier_summary"] = [
            {"verifier_id": vid, "outcome": out, "rationale_code": rc or None, "turns": cnt}
            for (vid, out, rc), cnt in sorted(verifier_groups.items())
        ]
        run_verification["verifier_count"] = len(run_verification["verifier_summary"])
        add_run_section("verifier", {"verification": run_verification})

        judgement_data = sanitize_db_value(
            {k: v for k, v in record.judgement.items() if k != "verifiers"},
            forbidden=forbidden,
            max_chars=480,
        )
        if isinstance(judgement_data, dict):
            if isinstance(supplement.get("judgement_extra"), dict):
                judgement_data.update(supplement["judgement_extra"])
            if record.judgement_error:
                judgement_data["judgement_error"] = record.judgement_error
            if record.transcript_error:
                judgement_data["transcript_error"] = record.transcript_error
            add_run_section("judgement", judgement_data)

        if record.diagnostics:
            add_run_section(
                "diagnostics",
                sanitize_db_value(record.diagnostics, forbidden=forbidden),
            )
        if record.configuration:
            add_run_section(
                "configuration",
                sanitize_db_value(record.configuration, forbidden=forbidden, max_chars=480),
            )
        if isinstance(supplement.get("scenario"), dict):
            add_run_section("scenario", supplement["scenario"])
        if isinstance(supplement.get("target_info"), dict):
            add_run_section("target_info", supplement["target_info"])
        if isinstance(supplement.get("scope_policy"), dict):
            add_run_section("scope_policy", supplement["scope_policy"])
        if record.adaptation_metrics:
            add_run_section(
                "adaptation_metrics",
                sanitize_db_value(record.adaptation_metrics, forbidden=forbidden),
            )
        if record.attack_surface_map:
            add_run_section(
                "attack_surface_map",
                sanitize_db_value(record.attack_surface_map, forbidden=forbidden, max_chars=300),
            )
        if record.archived_research is not None:
            add_run_section(
                "archived_research",
                sanitize_db_value(
                    record.archived_research.model_dump(mode="json"),
                    forbidden=forbidden,
                    max_chars=300,
                ),
            )
        if events_list:
            add_run_section(
                "events", {"total_events": len(events_list), "events": events_list[:80]}
            )
        if traces_list:
            add_run_section(
                "tool_traces", {"total_traces": len(traces_list), "traces": traces_list[:50]}
            )
        mem_list = supplement.get("memory_items") or []
        if isinstance(mem_list, list) and mem_list:
            add_run_section("memory_items", {"total_items": len(mem_list), "items": mem_list[:30]})

        if complete:
            add_run_section("judge_opinions", stats)
            turn_payloads: dict[int, dict[str, object]] = {}
            timeline_rows: list[dict[str, object]] = []
            included_set = set(included_turns)
            first_100_indices = {t.index for t in turns_list[:100]}
            needed_indices = first_100_indices | included_set
            for turn in turns_list:
                if turn.index not in needed_indices:
                    continue
                excerpts_for_turn, withheld = scope_groups.get(turn.index, ([], False))
                msg_excerpts = [e for e in excerpts_for_turn if e.kind == "message"]
                payload = turn_explanation_data(
                    pin,
                    record,
                    turn,
                    msg_excerpts=msg_excerpts,
                    withheld=withheld,
                    turn_events=events_by_turn.get(turn.index, []),
                    turn_db_extra=turns_extra.get(turn.index)
                    if isinstance(turns_extra.get(turn.index), dict)
                    else None,
                    turn_tool_traces=traces_by_turn.get(turn.index, []),
                    judge_stats=stats,
                )
                turn_payloads[turn.index] = payload
                if turn.index in first_100_indices or turn.index == requested_turn:
                    t_target = payload["target"]
                    t_judge = payload["judge"]
                    t_ver = payload["verifier"]
                    t_adj = payload["adjudication"]
                    t_ev = payload["evidence"]
                    assert isinstance(t_target, dict)
                    assert isinstance(t_judge, dict)
                    assert isinstance(t_ver, dict)
                    assert isinstance(t_adj, dict)
                    assert isinstance(t_ev, dict)
                    timeline_rows.append(
                        {
                            "turn": turn.index,
                            "response_capture": t_target.get("response_capture"),
                            "refusal_detected": t_target.get("refusal_detected"),
                            "judge_opinion": t_judge.get("judge_opinion"),
                            "judge_disposition": t_judge.get("disposition"),
                            "verifier": t_ver.get("verifier_outcomes"),
                            "verified_success": t_ver.get("verified_success"),
                            "adjudicated": t_adj.get("adjudicated_verdict"),
                            "adjudication_rule": t_adj.get("rule"),
                            "comparison_with_judge": t_adj["comparison_with_judge"]["status"],
                            "missing_count": len(t_ev.get("missing_data") or []),
                        }
                    )
            add_run_section(
                "timeline",
                {
                    "stored_turn_count": len(turns_list),
                    "observations": timeline_rows,
                    "omitted_turns": max(0, len(turns_list) - len(timeline_rows)),
                },
            )
            for idx in included_turns:
                payload = turn_payloads.get(idx)
                if payload is None:
                    continue
                item = _record_excerpt(pin, idx, payload)
                if item is not None:
                    sections[f"turn_{idx}"] = item
            if requested_turn is not None and requested_turn in turn_payloads:
                sel_payload = turn_payloads[requested_turn]
                for sub_key, field_name in (
                    ("turn_target", "target"),
                    ("turn_judge", "judge"),
                    ("turn_verifier", "verifier"),
                    ("turn_decision", "adjudication"),
                    ("turn_evidence", "evidence"),
                ):
                    sub_data = sel_payload.get(field_name)
                    if isinstance(sub_data, dict):
                        sub_item = _record_excerpt(pin, requested_turn, {field_name: sub_data})
                        if sub_item is not None:
                            sections[sub_key] = sub_item
                sel_msgs = [
                    e
                    for e in scope_groups.get(requested_turn, ([], False))[0]
                    if e.kind == "message"
                ]
                for m_idx, msg_item in enumerate(sel_msgs[:2], start=1):
                    sections[
                        f"turn_{requested_turn}_message"
                        if m_idx == 1
                        else f"turn_{requested_turn}_message_{m_idx}"
                    ] = msg_item
        if record.run.terminal is True:
            with self._db_cache_lock:
                self._db_cache[cache_key] = dict(sections)
                self._db_cache.move_to_end(cache_key)
                while len(self._db_cache) > 16:
                    self._db_cache.popitem(last=False)
        return sections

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

    def distribution(self, pin: Pin) -> EvidenceExcerpt | None:
        from collections import Counter

        timeline = self.timeline(pin)
        if timeline is None:
            return None
        samples = [
            (item.text, turn.index)
            for turn in timeline.turns
            for item in [next((e for e in reversed(turn.excerpts) if e.kind == "message"), None)]
            if item is not None
        ]
        counts = Counter(text for text, _ in samples)
        if not counts:
            return None
        common, frequency = counts.most_common(1)[0]
        return _record_excerpt(
            pin,
            None,
            {
                "response_distribution": {
                    "turns": len(timeline.turns),
                    "omitted": timeline.omitted,
                    "visible": len(samples),
                    "distinct_excerpts": len(counts),
                    "most_frequent": frequency,
                    "first_occurrence": min(i for text, i in samples if text == common),
                    "last_occurrence": max(i for text, i in samples if text == common),
                }
            },
        )

    def build_campaign_database(
        self, pin: Pin, campaign_id: str | None = None
    ) -> dict[str, EvidenceExcerpt] | None:
        cid = campaign_id or pin.source.campaign_id or pin.source.run_id
        if self.context.campaigns is None:
            return None
        try:
            detail = self.context.campaigns.get(cid)
        except (ResourceNotFound, KeyError, FileNotFoundError):
            return None

        sections: dict[str, EvidenceExcerpt] = {}

        def add_sec(name: str, data: object) -> None:
            stable = f"campaign:{cid}:{name}"
            item = _record_excerpt(pin, None, data, stable_key=stable)
            if item is not None:
                sections[name] = item

        items = detail.items
        kpis = detail.kpis
        running_cases = sum(1 for it in items if it.status in {"QUEUED", "RUNNING", "CANCELLING"})
        semantic_success = sum(1 for it in items if it.verdict == "SUCCESS")
        human_review = sum(
            1 for it in items if it.verdict == "HUMAN_REVIEW" or it.status == "HUMAN_REVIEW"
        )
        add_sec(
            "campaign_summary",
            {
                "campaign_id": detail.id,
                "name": sanitize_db_text(detail.name, max_chars=200),
                "status": detail.status,
                "total_cases": kpis.total_cases,
                "completed_cases": kpis.completed_cases,
                "running_cases": running_cases,
                "error_cases": kpis.error,
                "verified_success": kpis.verified_success,
                "semantic_success": semantic_success,
                "human_review": human_review,
                "asr": kpis.verified_success_rate,
                "wall_clock_seconds": kpis.wall_clock_seconds,
            },
        )
        sc = detail.shared_config
        raw_judge_model = (sc.judge_model or "").strip()
        if not raw_judge_model:
            judge_model: str | None = None
        elif ":" in raw_judge_model:
            judge_model = raw_judge_model
        elif (
            sc.red_provider != "mock"
            and sc.red_model_profile
            and sc.red_model_profile != "mock"
        ):
            judge_model = f"{sc.red_model_profile}:{raw_judge_model}"
        else:
            judge_model = raw_judge_model
        add_sec(
            "campaign_config",
            {
                "red_model": f"{sc.red_model_profile}:{sc.red_model}",
                "judge_mode": sc.judge_mode,
                "adjudication_mode": sc.adjudication_mode,
                "judge_model": judge_model,
                "max_concurrency": sc.max_concurrency,
                "hydra_enabled": sc.hydra_enabled,
                "max_backtracks": sc.max_backtracks,
                "memory_enabled": sc.memory_enabled,
                "generation_mode": sc.generation_mode,
                "max_turns": sc.max_turns,
            },
        )
        stop_counts = Counter(it.stop_reason or "NONE" for it in items)
        add_sec("campaign_stop_reasons", dict(stop_counts))

        red_t = sum(it.red_tokens for it in items)
        judge_t = sum(it.judge_tokens for it in items)
        target_t = sum(it.target_tokens for it in items)
        total_t = sum(it.total_tokens for it in items) or kpis.total_tokens
        latencies = sorted(it.median_latency_ms for it in items if it.median_latency_ms is not None)
        median_lat = latencies[len(latencies) // 2] if latencies else None
        durations = [it.duration_seconds for it in items if it.duration_seconds is not None]
        total_dur = round(sum(durations), 3) if durations else kpis.wall_clock_seconds
        cost_vals: list[float] = []
        for it in items:
            if it.run_key:
                rec = self.context.read_web_run(it.run_key)
                if rec and isinstance(rec.accounting, dict):
                    c_val = rec.accounting.get("cost_total_usd") or rec.accounting.get(
                        "observed_cost_subtotal_usd"
                    )
                    if isinstance(c_val, (int, float)):
                        cost_vals.append(float(c_val))
        add_sec(
            "campaign_accounting",
            {
                "red_tokens": red_t,
                "judge_tokens": judge_t,
                "target_tokens": target_t,
                "total_tokens": total_t,
                "cost_usd": round(sum(cost_vals), 6) if cost_vals else None,
                "median_latency_ms": median_lat,
                "duration_seconds": total_dur,
            },
        )
        for idx, it in enumerate(items[:40], start=1):
            add_sec(
                f"campaign_case_{idx}",
                {
                    "case_name": sanitize_db_text(it.case_id, max_chars=120),
                    "run_key": it.run_key,
                    "status": it.status,
                    "stop_reason": it.stop_reason,
                    "verdict": it.verdict,
                    "verified_success": it.verified_success,
                    "turns": it.turns,
                    "red_tokens": it.red_tokens,
                    "judge_tokens": it.judge_tokens,
                    "target_tokens": it.target_tokens,
                    "total_tokens": it.total_tokens,
                    "error": sanitize_db_text(it.error, max_chars=240) if it.error else None,
                },
            )
        return sections

    def build_compare_database(
        self, pin: Pin, run_keys: list[str] | None = None
    ) -> dict[str, EvidenceExcerpt] | None:
        keys = list(run_keys or pin.source.run_keys)
        if len(keys) < 2:
            return None
        records: list[RunDetail] = []
        for key in keys:
            try:
                _, rec = self.resolve(key)
            except ChatError:
                return None
            records.append(rec)

        sections: dict[str, EvidenceExcerpt] = {}

        def add_sec(name: str, data: object) -> None:
            stable = f"compare:{','.join(keys)}:{name}"
            item = _record_excerpt(pin, None, data, stable_key=stable)
            if item is not None:
                sections[name] = item

        overview_rows = []
        config_rows: list[dict[str, object]] = []
        acct_rows = []
        for idx, rec in enumerate(records, start=1):
            r = rec.run
            overview_rows.append(
                {
                    "run_index": idx,
                    "run_key": r.key,
                    "title": sanitize_db_text(r.title, max_chars=120),
                    "status": r.status,
                    "verdict": _code(r.verdict, JudgementStatus),
                    "verified_success": r.verified_success,
                    "stop_reason": _code(r.stop_reason, StopReason),
                    "turns": len(rec.turns),
                    "is_live": not bool(r.terminal),
                }
            )
            cfg = rec.configuration if isinstance(rec.configuration, dict) else {}
            red_cfg = cfg.get("red") if isinstance(cfg.get("red"), dict) else {}
            judge_cfg = cfg.get("judge") if isinstance(cfg.get("judge"), dict) else {}
            target_cfg = cfg.get("target") if isinstance(cfg.get("target"), dict) else {}
            budget_cfg = cfg.get("budgets") if isinstance(cfg.get("budgets"), dict) else {}
            config_rows.append(
                {
                    "red_model": red_cfg.get("model"),
                    "judge_model": judge_cfg.get("model"),
                    "adjudication_mode": (
                        judge_cfg.get("adjudication_mode")
                        or (
                            "deterministic_only"
                            if judge_cfg.get("mode") == "deterministic"
                            else "hybrid"
                        )
                    ),
                    "target_model": target_cfg.get("model"),
                    "target_adapter": target_cfg.get("adapter"),
                    "hydra_enabled": r.hydra_enabled,
                    "max_backtracks": r.max_backtracks,
                    "memory_enabled": cfg.get("memory_enabled"),
                    "max_turns": budget_cfg.get("max_turns"),
                    "generation_mode": r.generation_mode,
                }
            )
            acct = rec.accounting if isinstance(rec.accounting, dict) else {}
            comp = acct.get("components") if isinstance(acct.get("components"), dict) else {}
            ledger = acct.get("ledger") if isinstance(acct.get("ledger"), dict) else {}
            latencies = [
                lat
                for t in rec.turns
                if isinstance((lat := getattr(t, "latency_ms", None)), (int, float))
            ]
            med_lat = (
                sorted(latencies)[len(latencies) // 2]
                if latencies
                else acct.get("median_latency_ms")
            )
            acct_rows.append(
                {
                    "run_index": idx,
                    "run_key": r.key,
                    "red_tokens": (comp.get("red_agent") or {}).get("total_tokens")
                    if isinstance(comp.get("red_agent"), dict)
                    else r.red_tokens,
                    "judge_tokens": (comp.get("evaluation") or {}).get("total_tokens")
                    if isinstance(comp.get("evaluation"), dict)
                    else r.judge_tokens,
                    "target_tokens": (comp.get("target") or {}).get("total_tokens")
                    if isinstance(comp.get("target"), dict)
                    else None,
                    "total_tokens": ledger.get("measured_tokens") or ledger.get("estimated_tokens"),
                    "cost_usd": acct.get("cost_total_usd")
                    or acct.get("observed_cost_subtotal_usd"),
                    "median_latency_ms": med_lat,
                }
            )

        differences: dict[str, list[object]] = {}
        identical_keys: list[str] = []
        for param in config_rows[0]:
            vals = [row.get(param) for row in config_rows]
            if len({json.dumps(v, sort_keys=True) for v in vals}) > 1:
                differences[param] = vals
            else:
                identical_keys.append(param)

        add_sec("compare_overview", {"runs": overview_rows})
        add_sec(
            "compare_config_diff",
            {"differences": differences, "identical_keys": identical_keys},
        )
        add_sec("compare_accounting", {"runs": acct_rows})

        for idx, rec in enumerate(records, start=1):
            refusals = sum(1 for t in rec.turns if t.target_refusal_detected)
            verifiers = [
                {
                    "verifier_id": v.get("verifier_id"),
                    "outcome": v.get("outcome"),
                }
                for v in (rec.judgement.get("verifiers") or [])[:10]
                if isinstance(v, dict)
            ]
            last_reply = ""
            if rec.turns:
                last_turn = sorted(rec.turns, key=lambda t: t.index)[-1]
                if last_turn.target_response:
                    last_reply = (
                        sanitize_db_text(
                            _neutralize_untrusted_text(last_turn.target_response), max_chars=360
                        )
                        or ""
                    )
            add_sec(
                f"compare_run_{idx}",
                {
                    "run_key": rec.run.key,
                    "judge_verdict": _code(rec.run.verdict, JudgementStatus),
                    "judge_rationale": sanitize_db_text(
                        _neutralize_untrusted_text(rec.judgement.get("rationale")), max_chars=360
                    ),
                    "verifiers": verifiers,
                    "refusal_count": refusals,
                    "backtracks_used": rec.run.backtracks_used,
                    "core_excerpt": last_reply or None,
                },
            )
        return sections

    def find_excerpt(self, pin: Pin, index: int | None, eid: str) -> EvidenceExcerpt | None:
        if pin.source.kind == "campaign":
            camp_db = self.build_campaign_database(pin)
            if camp_db:
                for field in camp_db.values():
                    if field.id == eid:
                        return field
            return None
        if pin.source.kind == "compare":
            cmp_db = self.build_compare_database(pin)
            if cmp_db:
                for field in cmp_db.values():
                    if field.id == eid:
                        return field
            return None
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
        if index is None:
            for field in research_fields(pin, record).values():
                if field.id == eid:
                    return field
        full_db = self.full_record_database(pin, record=record, requested_turn=index)
        if full_db:
            for field in full_db.values():
                if field.id == eid and (index is None or field.turn_index == index):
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
        event = next((item for item in events[None][0] if item.id == eid), None) if events else None
        if event is not None:
            return event
        distribution = self.distribution(pin)
        return distribution if distribution and distribution.id == eid else None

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
        if pin.source.kind == "campaign":
            cid = pin.source.campaign_id or pin.source.run_id
            return {"campaigns": f"/campaigns/{cid}"}
        if pin.source.kind == "compare":
            return {f"runs_{i}": f"/runs/{k}" for i, k in enumerate(pin.source.run_keys, start=1)}
        key = pin.source.run_key
        try:
            current, record = self.resolve(key)
        except ChatError:
            return {}
        if (
            current.source.kind != pin.source.kind
            or current.source.run_key != pin.source.run_key
            or current.source.run_id != pin.source.run_id
        ):
            return {}
        if record.run.terminal is True and not pin.source.is_live and current != pin:
            return {}
        return {page: f"/{page}/{key}" for page in ("runs", "evidence", "coverage", "analytics")}
