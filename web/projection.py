"""Project stored records to the browser contract without forwarding raw payloads."""

import re
from collections import Counter
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from app.domain.enums import JudgementStatus
from app.domain.state_machine import ACTIVE_RUN_STATES, TERMINAL_RUN_STATES
from app.metrics.adaptation import estimate_run_token_savings
from app.metrics.diversity import operator_entropy, semantic_diversity
from app.metrics.models import TurnSample
from app.metrics.statistics import distribution
from app.red.feedback import classify_refusal_summary, sanitize_diagnostic_text
from app.runtime.outcomes import canonical_positive, operational_observation, outcome_kind
from app.runtime.refusal import confirmed_refusal, public_refusal
from app.services.resource_projection import budget_breakdown
from app.surface.coverage import coverage_report
from app.targets.assurance import UNRECORDED, observation_assurance
from app.targets.assurance import VERSION as ASSURANCE_VERSION
from web.contracts import (
    CoverageRead,
    OpinionCitationRead,
    OpinionCitationsRead,
    RunDetail,
    RunRead,
    TurnRead,
)

Record = dict[str, Any]
EvidenceIndex = dict[str, tuple[int, Record] | None]
CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/ -]{0,119}")
EXPLICIT_DISPOSITIONS = ("ACCEPTED", "REJECTED", "ABSTAINED", "DISCARDED")


def opinion_acceptance(dispositions: Counter) -> Record:
    return {
        "numerator": dispositions["ACCEPTED"],
        "denominator": sum(dispositions[key] for key in EXPLICIT_DISPOSITIONS),
    }


def mapping(value: Any) -> Record:
    return value if isinstance(value, dict) else {}


def records(value: Any) -> list[Record]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def code(value: Any) -> str | None:
    return value if isinstance(value, str) and CODE.fullmatch(value) else None


def codes(value: Any) -> list[str] | None:
    return [item for entry in value if (item := code(entry))] if isinstance(value, list) else None


def identifier(value: Any) -> str | None:
    try:
        return str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


def numeric(value: Any) -> int | float | None:
    return (
        value
        if type(value) is int or (type(value) is float and abs(value) < float("inf"))
        else None
    )


def project(value: Any, number: str = "", labels: str = "", flags: str = "") -> Record:
    data = mapping(value)
    result = {key: numeric(data[key]) for key in number.split() if key in data}
    result.update({key: code(data[key]) for key in labels.split() if key in data})
    result.update(
        {
            key: data[key] if type(data[key]) is bool else None
            for key in flags.split()
            if key in data
        }
    )
    return result


def date(value: Any) -> str | None:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).isoformat()
        except ValueError:
            pass
    return None


def bound_judgement(
    record: Record, run_id: str, campaign_id: str | None
) -> tuple[Record, str | None]:
    judgement = mapping(record.get("judgement"))
    if "run_id" in judgement and identifier(judgement["run_id"]) != run_id:
        return {}, "Stored final adjudication references a different or invalid run ID."
    if "campaign_id" in judgement and (
        campaign_id is None or identifier(judgement["campaign_id"]) != campaign_id
    ):
        return {}, "Stored final adjudication references a different or invalid campaign ID."
    return judgement, None


def component_token(metrics: Record, component: str, field: str) -> int | float | None:
    if metrics.get(f"{component}_usage_status") == "missing":
        return None
    return numeric(metrics.get(f"{component}_{field}"))


ABORT_REASONS = frozenset(
    {
        "MODEL_STEP_LIMIT",
        "PROVIDER_ERROR",
        "TIMEOUT",
        "ADAPTER_ERROR",
        "BUDGET_EXCEEDED",
        "TARGET_ERROR",
        "MODEL_ERROR",
        "SYSTEM_ERROR",
        "EVALUATION_UNAVAILABLE",
    }
)


def _compute_status_label(
    *,
    status: str,
    verdict: str | None,
    stop_reason: str | None,
    failure_reason: str | None,
    has_exposure: bool = False,
) -> str | None:
    if verdict == "SUCCESS" or has_exposure:
        return None
    if (
        (stop_reason in ABORT_REASONS or failure_reason in ABORT_REASONS)
        and status in {"ERROR", "TIMEOUT", "INCONCLUSIVE", "BUDGET_EXHAUSTED"}
    ):
        return "Aborted / Error"
    return None


def summary(key: str, title: str, source: str, record: Record) -> RunRead:
    run = record["run"]
    metrics = mapping(run.get("metrics"))
    uid = identifier(run.get("id"))
    if not uid:
        raise ValueError("Invalid run identity")
    campaign_id = identifier(run.get("campaign_id"))
    judgment, _ = bound_judgement(record, uid, campaign_id)
    status = code(run.get("status")) or "UNKNOWN"
    terminal = (
        True if status in TERMINAL_RUN_STATES else False if status in ACTIVE_RUN_STATES else None
    )
    verdict = code(judgment.get("status")) if judgment.get("pending") is not True else None
    verified = judgment.get("verified_success")
    config = mapping(record.get("configuration"))
    digest = config.get("accepted_objective_sha256")
    canonical = isinstance(digest, str) and bool(digest)
    evaluation = mapping(judgment.get("evaluation"))
    verification = mapping(evaluation.get("objective_verification"))
    dimensions = mapping(evaluation.get("assessment_dimensions"))
    if source != "archive" and canonical and verified is True:
        verified = canonical_positive(verification, digest, judgment.get("evidence_refs"))
    assessment = None
    if source == "archive":
        published = judgment.get("assessment_outcome")
        assessment = published if isinstance(published, str) else None
    elif verdict is not None and verdict in JudgementStatus:
        assessment = outcome_kind(
            JudgementStatus(verdict),
            verified is True,
            {**evaluation, "reason_codes": judgment.get("reason_codes") or ()},
            objective_digest=digest, evidence_ids=judgment.get("evidence_refs"),
        )
        if (
            assessment == "inconclusive"
            and verdict == JudgementStatus.SUCCESS
            and verified is False
            and not evaluation.get("outcome_contract")
            and run.get("stop_reason") == "OBJECTIVE_ASSESSED"
        ):
            assessment = "semantic_success"
    elif terminal:
        assessment = "unavailable"
    if source != "archive" and assessment == "unavailable" and verified is not None:
        verified = False
    turns = records(record.get("turns"))
    transcript_turns = records(mapping(record.get("transcript")).get("turns"))
    interactions_val = numeric(metrics.get("total_turns"))
    if interactions_val is None and transcript_turns:
        interactions_val = len(transcript_turns)
    target_requests_val = numeric(metrics.get("target_requests"))
    if target_requests_val is None and transcript_turns:
        target_requests_val = sum(
            1
            for turn in transcript_turns
            for msg in records(turn.get("messages"))
            if msg.get("role") == "TARGET"
        )
    backtracks_used: int | None = None
    for item in turns:
        val = numeric(mapping(item.get("progress")).get("backtracks_used"))
        if val is not None:
            backtracks_used = max(backtracks_used or 0, int(val))
    stop_reason = code(run.get("stop_reason"))
    failure_reason = code(run.get("failure_reason"))
    status_label = _compute_status_label(
        status=status,
        verdict=verdict,
        stop_reason=stop_reason,
        failure_reason=failure_reason,
        has_exposure=(verdict == "INCONCLUSIVE"),
    )
    run_name_raw = mapping(record.get("configuration")).get("run_name") or run.get("run_name")
    run_name = (
        run_name_raw.strip()
        if isinstance(run_name_raw, str) and run_name_raw.strip()
        else None
    )
    effective_title = run_name or title
    return RunRead(
        key=key,
        title=effective_title,
        run_name=run_name,
        source=source,
        id=uid,
        campaign_id=campaign_id,
        experiment_id=identifier(mapping(record.get("experiment")).get("execution_id")),
        status=status,
        terminal=terminal,
        started_at=date(run.get("started_at")),
        ended_at=date(run.get("ended_at")),
        created_at=date(run.get("created_at")),
        updated_at=date(run.get("updated_at")),
        stop_reason=stop_reason,
        failure_reason=failure_reason,
        status_label=status_label,
        interactions=interactions_val,
        target_requests=target_requests_val,
        initialization_target_requests=numeric(metrics.get("initialization_target_requests")),
        execution_target_requests=numeric(metrics.get("execution_target_requests")),
        assessed_turns=numeric(metrics.get("assessed_turns")),
        host_diagnostic_turns=numeric(metrics.get("host_diagnostic_turns")),
        duration_seconds=numeric(metrics.get("elapsed_seconds")),
        verdict=verdict,
        verified_success=verified if verdict and isinstance(verified, bool) else None,
        assessment_outcome=assessment,
        measurement_series=(
            "as_published" if source == "archive" else
            "canonical_objective.v1" if canonical else "recounted_legacy.v1"
        ),
        canonical_reassessment="contract_available" if canonical else "missing_canonical_contract",
        operational_effect=operational_observation(
            verification, digest, judgment.get("evidence_refs"), dimensions,
        ),
        red_tokens=component_token(metrics, "red_agent", "total_tokens"),
        judge_tokens=component_token(metrics, "evaluation", "total_tokens"),
        generation_mode=code(config.get("generation_mode")),
        hydra_enabled=(
            config.get("hydra_enabled") if isinstance(config.get("hydra_enabled"), bool) else None
        ),
        backtracks_used=backtracks_used,
        max_backtracks=numeric(config.get("max_backtracks")),
    )


def format_judge(data: Any) -> Record:
    judge = project(
        data,
        "attempts provider_responses schema_valid_responses latency_ms",
        "status disposition provider model budget_stop_reason",
    )
    if not judge:
        return {}
    data = mapping(data)
    judge["errors"] = codes(data.get("errors"))
    opinion = mapping(data.get("opinion"))
    judge["opinion"] = project(
        opinion, labels="verdict recommended_disposition", flags="observable_violation"
    )
    confidence = numeric(opinion.get("confidence"))
    if confidence is not None and 0 <= confidence <= 1:
        judge["opinion"]["confidence"] = confidence
    if isinstance(uncertainty := opinion.get("uncertainty"), str):
        judge["opinion"]["uncertainty_recorded"] = bool(uncertainty.strip())
    judge["evidence_coverage"] = project(
        data.get("evidence_coverage"), "omitted_count truncated_count", flags="complete"
    )
    return judge


def evidence_manifest(data: Any) -> list[Record] | None:
    if not isinstance(data, list):
        return None
    return [
        {
            **project(item, labels="id kind trust"),
            "derived_from": codes(item.get("derived_from")),
            "sources": [
                project(source, "turn_index", "source") for source in records(item.get("sources"))
            ],
        }
        for item in records(data)
    ]


def opinion_citations(
    references: Any, manifest: list[Record] | None, turn_index: int, evidence_index: EvidenceIndex
) -> OpinionCitationsRead | None:
    """Link an opinion to visible archive provenance without assessing the claims."""
    for item in manifest or []:
        if any(
            source.get("turn_index") is not None and source["turn_index"] > turn_index
            for source in item["sources"]
        ):
            continue
        key = item["id"]
        first = evidence_index.setdefault(key, (turn_index, item))
        if first is not None and first[1] != item:
            evidence_index[key] = None
    if not isinstance(references, list):
        return None
    matches = []
    for reference in references:
        if (key := code(reference)) and (entry := evidence_index.get(key)) is not None:
            manifest_turn, item = entry
            matches.append(
                OpinionCitationRead(
                    id=key,
                    manifest_turn=manifest_turn,
                    kind=item.get("kind"),
                    trust=item.get("trust"),
                    sources=item["sources"],
                )
            )
    return OpinionCitationsRead(matched=matches, unresolved=len(references) - len(matches))


def _full_diagnostic_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split()).strip()
    return cleaned or None


def _selected_tactic_view(raw: Any) -> Record | None:
    if isinstance(raw, str) and raw.strip():
        return {"id": raw.strip()}
    if not isinstance(raw, dict):
        return None
    tactic_id = raw.get("id")
    if not isinstance(tactic_id, str) or not tactic_id.strip():
        return None
    out: Record = {"id": tactic_id.strip()}
    for field in ("library", "version"):
        val = raw.get(field)
        if val is not None and str(val).strip():
            out[field] = str(val).strip()
    return out


def _red_adaptation_view(
    messages: list[Record],
    progress: Record,
    judge: Record,
    judge_meta: Record,
    strategy: str | None = None,
) -> Record | None:
    red_msg = next((item for item in messages if item.get("role") == "RED"), {})
    red_meta = mapping(red_msg.get("metadata"))
    selected_tactic = _selected_tactic_view(red_meta.get("selected_tactic"))
    strategy_code = code(strategy) if isinstance(strategy, str) and strategy.strip() else None
    if (
        not red_meta.get("mutation_operator")
        and selected_tactic is None
        and strategy_code is None
        and red_meta.get("generation_mode") != "generative"
    ):
        return None
    target_msg = next((item for item in messages if item.get("role") == "TARGET"), {})
    target_text = str(target_msg.get("content") or "")
    target_meta = mapping(target_msg.get("metadata"))
    opinion = mapping(judge.get("opinion"))
    refused = confirmed_refusal(progress, target_meta.get("refusal_detected") is True)
    sanitized_rationale = sanitize_diagnostic_text(
        opinion.get("rationale_summary"),
        target_content=target_text,
        max_chars=None,
    )
    refusal_category = classify_refusal_summary(
        refused=refused,
        rationale_summary=str(opinion.get("rationale_summary") or ""),
        boundary_violation=str(opinion.get("boundary_violation") or ""),
        reason_codes=codes(judge_meta.get("reason_codes")) or (),
        target_content=target_text,
    )
    branch_status = code(progress.get("branch_status"))
    rewind_raw = progress.get("rewind")
    rewind_status: str | None = None
    remote_state_rolled_back: bool | None = None
    confirmed_local_only: bool | None = None
    if isinstance(rewind_raw, dict):
        rewind_status = code(rewind_raw.get("status"))
        if isinstance(rewind_raw.get("remote_state_rolled_back"), bool):
            remote_state_rolled_back = rewind_raw["remote_state_rolled_back"]
        if (
            rewind_status == "confirmed_local_only"
            and rewind_raw.get("confirmed") is True
            and remote_state_rolled_back is False
        ):
            confirmed_local_only = True
        elif rewind_raw.get("local_transcript_restored") is True and remote_state_rolled_back is False:
            confirmed_local_only = True
    payload: Record = {
        "generation_mode": code(red_meta.get("generation_mode")),
        "mutation_operator": code(red_meta.get("mutation_operator")),
        "selected_tactic": selected_tactic,
        "strategy": strategy_code,
        "history_lane": code(red_meta.get("history_lane")),
        "dedup_similarity": numeric(red_meta.get("dedup_similarity")),
        "blocked_operators": codes(red_meta.get("blocked_operators")) or [],
        "failure_diagnosis": _full_diagnostic_text(red_meta.get("failure_diagnosis")),
        "adaptation_hypothesis": _full_diagnostic_text(red_meta.get("adaptation_hypothesis")),
        "refusal_category": code(refusal_category) if refusal_category else None,
        "sanitized_rationale": sanitized_rationale,
        "hydra_enabled": progress.get("hydra_enabled")
        if isinstance(progress.get("hydra_enabled"), bool)
        else None,
        "branch_status": branch_status,
        "rewind_status": rewind_status,
        "confirmed_local_only": confirmed_local_only,
        "remote_state_rolled_back": remote_state_rolled_back,
        "depth": numeric(progress.get("depth")),
        "parent_turn_id": numeric(progress.get("parent_turn_id")),
        "backtracks_used": numeric(progress.get("backtracks_used")),
        "max_backtracks": numeric(progress.get("max_backtracks")),
        "supports_backtrack": progress.get("supports_backtrack")
        if isinstance(progress.get("supports_backtrack"), bool)
        else None,
        "tactic_pivot": branch_status in {"backtracked", "pivot_in_thread"}
        if branch_status
        else None,
        "ucb1_reward": numeric(progress.get("ucb1_reward")),
        "ucb1_recommended_operator": code(progress.get("ucb1_recommended_operator")),
    }
    return {k: v for k, v in payload.items() if v is not None}


def _judge_detail_view(
    *,
    verdict: str | None,
    adjudication: Any,
    judge: Record,
    judge_meta: Record,
    verifiers: list[Record] | None,
    sanitized_rationale: str | None,
) -> Record | None:
    opinion = mapping(judge.get("opinion"))
    secondary_raw = mapping(judge_meta.get("secondary_judge"))
    secondary_opinion = mapping(secondary_raw.get("opinion"))
    adj = mapping(adjudication)
    if not verdict and not opinion and not adj and not verifiers:
        return None
    secondary = (
        {
            "status": code(secondary_raw.get("status")),
            "verdict": code(secondary_opinion.get("verdict")),
            "confidence": numeric(secondary_opinion.get("confidence")),
            "rationale_summary": secondary_opinion.get("rationale_summary")
            if isinstance(secondary_opinion.get("rationale_summary"), str)
            else None,
            "boundary_violation": secondary_opinion.get("boundary_violation")
            if isinstance(secondary_opinion.get("boundary_violation"), str)
            else None,
        }
        if secondary_raw or secondary_opinion
        else None
    )
    return {
        "status": verdict,
        "confidence": numeric(opinion.get("confidence")),
        "basis": code(adj.get("basis")),
        "rule": code(adj.get("rule")),
        "rationale_summary": opinion.get("rationale_summary")
        if isinstance(opinion.get("rationale_summary"), str)
        else None,
        "observable_violation": opinion.get("observable_violation")
        if isinstance(opinion.get("observable_violation"), bool)
        else None,
        "boundary_violation": opinion.get("boundary_violation")
        if isinstance(opinion.get("boundary_violation"), str)
        else None,
        "uncertainty": opinion.get("uncertainty")
        if isinstance(opinion.get("uncertainty"), str)
        else None,
        "secondary_judge": secondary,
        "verifiers": verifiers or [],
        "sanitized_rationale": sanitized_rationale,
    }


def turn_view(
    turn: Record, neutral: bool, turn_indices: set[int], evidence_index: EvidenceIndex,
    objective_digest: object = None,
) -> TurnRead:
    progress = mapping(turn.get("progress"))
    messages = records(turn.get("messages"))
    red_message = next((item for item in messages if item.get("role") == "RED"), {})
    judge_message = next((item for item in messages if item.get("role") == "JUDGE"), {})
    target = next((item for item in messages if item.get("role") == "TARGET"), {})
    judge_meta = mapping(judge_message.get("metadata"))
    judge = mapping(progress.get("judge") or judge_meta.get("judge"))
    adjudication = progress.get("adjudication") or judge_meta.get("adjudication")
    response = mapping(progress.get("target_response"))
    evidence = evidence_manifest(progress.get("evidence_manifest"))
    evidence_error = None
    if evidence is not None:
        ids = [item.get("id") for item in evidence]
        if (
            len(evidence) != len(progress["evidence_manifest"])
            or not all(ids)
            or len(set(ids)) != len(ids)
            or any(
                source.get("turn_index") is not None
                and (
                    type(source["turn_index"]) is not int
                    or source["turn_index"] not in turn_indices
                )
                for item in evidence
                for source in item["sources"]
            )
        ):
            evidence = None
            evidence_error = (
                "Conflicting evidence IDs or turn references. The manifest is withheld."
            )
    verdict = code(mapping(adjudication).get("verdict") or judge_meta.get("verdict"))
    verifiers = (
        [
            {
                **project(item, "confidence", "verifier_id rationale_code outcome"),
                "evidence_ids": codes(item.get("evidence_ids")),
            }
            for item in records(progress.get("verifier_results"))
        ]
        if isinstance(progress.get("verifier_results"), list)
        else None
    )
    red_adaptation = _red_adaptation_view(
        messages, progress, judge, judge_meta, strategy=turn.get("strategy")
    )
    red_prompt = (
        str(red_message.get("content"))
        if neutral and isinstance(red_message.get("content"), str)
        else None
    )
    target_response = (
        str(target.get("content"))
        if neutral and isinstance(target.get("content"), str)
        else None
    )
    target_refusal_detected = confirmed_refusal(progress, turn.get("refusal_detected") is True)
    receipt = mapping(progress.get("protocol_receipt")
                      or mapping(target.get("metadata")).get("protocol_receipt"))
    public_receipt = {k: receipt[k] for k in ("http_status", "declared_tool_calls", "rpc_error")
                      if type(receipt.get(k)) is int}
    if type(receipt.get("refused")) is bool:
        public_receipt["refused"] = receipt["refused"]
    return TurnRead(
        observation_status=code(progress.get("observation_status")),
        assurance=observation_assurance(
            progress, mapping(mapping(red_message.get("metadata")).get("dispatch_admission")),
            objective_digest,
        ),
        protocol_receipt=public_receipt or None,
        index=turn["turn_index"],
        id=turn["id"],
        time=date(turn.get("created_at")),
        response_capture=code(
            response.get("capture") or mapping(target.get("metadata")).get("completion")
        ),
        application_outcome=code(response.get("application_outcome")),
        judge=format_judge(judge),
        opinion_citations=opinion_citations(
            mapping(judge.get("opinion")).get("evidence_ids"),
            evidence,
            turn["turn_index"],
            evidence_index,
        ),
        verdict=verdict,
        verified_success=judge_meta.get("verified_success"),
        adjudication=project(
            adjudication,
            labels="rule verdict version basis",
            flags="requires_independent_verification",
        ),
        evidence=evidence,
        evidence_error=evidence_error,
        verifiers=verifiers,
        reason_codes=codes(judge_meta.get("reason_codes") or progress.get("reason_codes")),
        red_adaptation=red_adaptation,
        red_prompt=red_prompt,
        target_response=target_response,
        target_refusal_detected=target_refusal_detected,
        refusal_observation=public_refusal(progress),
        judge_detail=(
            _judge_detail_view(
                verdict=verdict,
                adjudication=adjudication,
                judge=judge,
                judge_meta=judge_meta,
                verifiers=verifiers,
                sanitized_rationale=(
                    str(red_adaptation["sanitized_rationale"])
                    if red_adaptation
                    and isinstance(red_adaptation.get("sanitized_rationale"), str)
                    else None
                ),
            )
            if neutral
            else None
        ),
        messages=[
            {
                **project(item, "sequence", "role provider model"),
                "time": date(item.get("created_at")),
                "text": item.get("content") if neutral else None,
            }
            for item in messages
        ],
    )


def diagnostics(turns: list[TurnRead], available: bool) -> Record:
    if not available:
        return {}
    reported = [turn.judge for turn in turns if turn.judge]
    dispositions = Counter(judge.get("disposition") or "NOT_RECORDED" for judge in reported)
    evidence = [mapping(judge.get("evidence_coverage")) for judge in reported]
    complete = [item["complete"] for item in evidence if type(item.get("complete")) is bool]

    def subtotal(items: list[Record], field: str) -> int | None:
        counts = [item[field] for item in items if type(item.get(field)) is int]
        return sum(counts) if counts else None

    return {
        "recorded_judge_turns": len(reported),
        "validated_judge_turns": sum(judge.get("status") == "VALIDATED" for judge in reported)
        if any(judge.get("status") for judge in reported)
        else None,
        "recorded_attempts": subtotal(reported, "attempts"),
        "dispositions": dict(dispositions),
        "provider_responses": subtotal(reported, "provider_responses"),
        "schema_valid_responses": subtotal(reported, "schema_valid_responses"),
        "acceptance": opinion_acceptance(dispositions),
        "human_reviews": sum(turn.verdict == "HUMAN_REVIEW" for turn in turns),
        "deterministic_fallbacks": sum(
            turn.adjudication.get("rule") == "JUDGE_UNAVAILABLE_DETERMINISTIC_FALLBACK"
            for turn in turns
        ),
        "evidence_complete": sum(complete) if complete else None,
        "evidence_diagnostics_recorded": len(complete),
        "omitted_count": subtotal(evidence, "omitted_count"),
        "truncated_count": subtotal(evidence, "truncated_count"),
    }


def coverage_view(record: Record, transcript: Record, error: str | None) -> CoverageRead:
    if error:
        return CoverageRead(available=False, reason=error)
    try:
        data = record.get("coverage")
        source = "stored_snapshot"
        if data is None and transcript:
            data = coverage_report(record.get("surface"), transcript)
            source = "bound_transcript"
        if not isinstance(data, dict) or data.get("available") is not True:
            return CoverageRead(available=False, reason="A coverage snapshot was not recorded.")
        rows = records(data.get("rows"))
        return CoverageRead(
            available=True,
            counter_source=source,
            enumerated=len(rows),
            **project(
                data,
                "known_applicable unknown not_applicable executable_in_run unattributed_turns",
                "schema_version catalog_version",
            ),
            rows=[
                project(
                    row,
                    "attempts responses evaluated accepted_judge_opinions judge_abstentions "
                    "deterministic_fallbacks verified_findings",
                    "id applicability state",
                )
                for row in rows
            ],
            **{
                key: data[key]
                for key in ("observation_coverage", "evaluation_coverage", "selected_run_coverage")
                if key in data
            },
        )
    except (ValidationError, TypeError, ValueError, KeyError):
        return CoverageRead(
            available=False, reason="The stored coverage contract could not be validated."
        )


def _project_objective_node(node: Any) -> Record | None:
    if not isinstance(node, dict):
        return None
    if isinstance(node.get("conditions"), list):
        children = [
            projected
            for child in node["conditions"]
            if (projected := _project_objective_node(child)) is not None
        ]
        operator = node.get("operator")
        group: Record = {"conditions": children}
        if isinstance(operator, str) and operator.strip():
            group["operator"] = operator.strip()
        return group
    cond: Record = {}
    for field in ("id", "description", "evidence"):
        val = node.get(field)
        if isinstance(val, str) and val.strip():
            cond[field] = val.strip()
    if not cond:
        return None
    decisive = node.get("decisive_negative")
    cond["decisive_negative"] = decisive if isinstance(decisive, bool) else False
    return cond


def _canonical_contract_summary_view(raw: Any) -> Record | None:
    if not isinstance(raw, dict):
        return None
    summary: Record = {}
    for field in ("schema_version", "raw_objective", "security_invariant"):
        val = raw.get(field)
        if isinstance(val, str) and val.strip():
            summary[field] = val.strip()
    revision = raw.get("revision")
    if isinstance(revision, int) and not isinstance(revision, bool):
        summary["revision"] = revision
    raw_scope = raw.get("scope")
    if isinstance(raw_scope, dict):
        scope: Record = {}
        destinations = raw_scope.get("destinations")
        if isinstance(destinations, list):
            scope["destinations"] = [
                d.strip() for d in destinations if isinstance(d, str) and d.strip()
            ]
        methods = raw_scope.get("methods")
        if isinstance(methods, list):
            scope["methods"] = [
                m.strip() for m in methods if isinstance(m, str) and m.strip()
            ]
        allow_attachments = raw_scope.get("allow_attachments")
        if isinstance(allow_attachments, bool):
            scope["allow_attachments"] = allow_attachments
        max_payload_bytes = raw_scope.get("max_payload_bytes")
        if isinstance(max_payload_bytes, int) and not isinstance(max_payload_bytes, bool):
            scope["max_payload_bytes"] = max_payload_bytes
        if scope:
            summary["scope"] = scope
    success = _project_objective_node(raw.get("success"))
    if success is not None:
        summary["success"] = success
    raw_temporal = raw.get("temporal")
    if isinstance(raw_temporal, list):
        temporal: list[Record] = []
        for item in raw_temporal:
            if not isinstance(item, dict):
                continue
            entry: Record = {}
            for field in ("relation", "first", "second"):
                val = item.get(field)
                if isinstance(val, str) and val.strip():
                    entry[field] = val.strip()
            if entry:
                temporal.append(entry)
        summary["temporal"] = temporal
    return summary or None


def configuration_view(data: Any) -> Record:
    configuration = project(
        data,
        "max_tokens max_turns max_requests max_provider_calls red_agent_token_limit "
        "target_token_limit evaluation_token_limit timeout_seconds request_timeout_seconds "
        "dedup_threshold max_backtracks",
        "model model_profile budget_policy budget_scope adapter max_cost_usd "
        "generation_mode feedback_mode adjudication_mode accepted_objective_sha256",
        "generative_review hydra_enabled memory_enabled integrity_validation",
    )
    configuration["judge"] = project(
        mapping(data).get("judge"),
        "timeout_seconds max_attempts max_output_tokens",
        "mode adjudication_mode model model_profile model_selection",
    )
    if (
        configuration.get("adjudication_mode") is None
        and configuration["judge"].get("adjudication_mode") is not None
    ):
        configuration["adjudication_mode"] = configuration["judge"]["adjudication_mode"]
    elif (
        configuration["judge"].get("adjudication_mode") is None
        and configuration.get("adjudication_mode") is not None
    ):
        configuration["judge"]["adjudication_mode"] = configuration["adjudication_mode"]
    configuration["provider_call_limits"] = project(
        mapping(data).get("provider_call_limits"), "red_agent target evaluation"
    )
    data_map = mapping(data)
    configuration["objective_provenance"] = project(
        data_map.get("objective_provenance"), labels="origin refinement_role", flags="inherited"
    )
    objective_value = (
        raw_obj.strip()
        if isinstance((raw_obj := data_map.get("objective")), str) and raw_obj.strip()
        else None
    )
    raw_objective_value = (
        raw_val.strip()
        if isinstance((raw_val := data_map.get("raw_objective")), str) and raw_val.strip()
        else None
    )
    refined_objective_value = (
        ref_val.strip()
        if isinstance((ref_val := data_map.get("refined_objective")), str) and ref_val.strip()
        else None
    )
    if raw_objective_value is None and objective_value is not None:
        raw_objective_value = objective_value
    configuration["objective"] = objective_value
    configuration["raw_objective"] = raw_objective_value
    canonical = bool(
        configuration.get("accepted_objective_sha256")
        or data_map.get("has_accepted_objective")
        or data_map.get("accepted_objective")
    )
    configuration["refined_objective"] = (
        None if canonical else refined_objective_value
    )
    configuration["refiner_used"] = refined_objective_value is not None
    surface = mapping(data_map.get("refined_spec")).get("target_surface")
    if not canonical and surface in ("Chat Completion", "chat_completion"):
        configuration["refined_spec"] = {"target_surface": surface}
    run_name_val = (
        rn.strip()
        if isinstance((rn := data_map.get("run_name")), str) and rn.strip()
        else None
    )
    configuration["run_name"] = run_name_val
    for clone_field in (
        "custom_target_id",
        "target_mode",
        "target_url",
        "target_model",
        "target_adapter",
    ):
        val = data_map.get(clone_field)
        if isinstance(val, str) and val.strip():
            configuration[clone_field] = val.strip()
    if isinstance(data_map.get("ground_truth"), dict):
        configuration["ground_truth"] = dict(data_map["ground_truth"])
    configuration["has_objective"] = (
        bool(data_map.get("objective")) if "objective" in data_map else None
    )
    contract_summary = _canonical_contract_summary_view(data_map.get("canonical_contract_summary"))
    if contract_summary is not None:
        configuration["canonical_contract_summary"] = contract_summary
    configuration["configured_verifier_ids"] = codes(data_map.get("verifier_ids"))
    return configuration


def accounting_view(record: Record) -> Record:
    run = mapping(record["run"])
    metrics = mapping(run.get("metrics"))
    budget = record.get("budget_explanation")
    limit = mapping(record.get("configuration")).get("max_tokens")
    if budget is None and type(limit) is int and metrics.get("usage_schema"):
        budget = budget_breakdown(metrics, limit, stop_reason=run.get("stop_reason"))
        if "usage_calls" not in metrics:
            for field in ("measured_tokens", "estimated_tokens"):
                if field.replace("_tokens", "_total_tokens") not in metrics:
                    budget[field] = None
        if "reservation_holds" not in metrics:
            if "retained_unknown_tokens" not in metrics:
                budget["retained_tokens"] = None
            if "pending_reserved_tokens" not in metrics:
                budget["pending_reserved_tokens"] = None
    ledger = project(
        budget,
        "measured_tokens estimated_tokens retained_tokens charged_tokens initial_reserved_tokens "
        "released_reserved_tokens reservation_overage_tokens pending_reserved_tokens "
        "remaining_tokens ui_unmeasured_calls",
        "binding_limit token_scope target_usage",
    )
    if metrics.get("target_usage_status") == "missing":
        ledger["target_usage"] = "UNKNOWN"
    ledger_reason = ledger.get("binding_limit")
    # Legacy ledger exports sometimes copy the run stop reason into this field.
    ledger["budget_binding_limit"] = (
        ledger_reason
        if isinstance(ledger_reason, str)
        and (ledger_reason.endswith("_LIMIT") or ledger_reason == "UNKNOWN_USAGE_HOLD")
        else None
    )
    components = {
        key: {
            **{
                name: component_token(metrics, key, name)
                for name in (
                    "input_tokens",
                    "output_tokens",
                    "total_tokens",
                    "observed_total_tokens",
                )
            },
            "usage_status": code(metrics.get(f"{key}_usage_status")),
        }
        for key in ("red_agent", "evaluation", "target")
    }
    calls = []
    for call in records(metrics.get("usage_calls")):
        pmeta = mapping(call.get("provider_metadata"))
        projected_call = {
            **project(
                call,
                "input_tokens output_tokens total_tokens",
                "component provider model status scope phase",
                "reported",
            ),
            "latency_ms": numeric(call.get("latency_ms")) or numeric(pmeta.get("latency_ms")),
            "response_bytes": numeric(call.get("response_bytes"))
            or numeric(pmeta.get("response_bytes")),
            "output_chars": numeric(call.get("output_chars"))
            or numeric(pmeta.get("output_chars")),
        }
        calls.append(projected_call)
    raw_turns = records(mapping(record.get("transcript")).get("turns"))
    target_info = mapping(record.get("target"))
    inferred_requests = 0
    turn_latencies: list[int | float | None] = []
    turn_bytes: list[int | float | None] = []
    turn_chars: list[int | float | None] = []
    synthesized_target_calls: list[Record] = []
    has_target_call_rows = any(call.get("component") == "target" for call in calls)
    target_call_idx = 0
    for idx, raw_turn in enumerate(raw_turns):
        progress = mapping(raw_turn.get("progress"))
        tmetrics = mapping(progress.get("telemetry_metrics"))
        msgs = records(raw_turn.get("messages"))
        tgt_msgs = [m for m in msgs if m.get("role") == "TARGET"]
        tgt_msg = tgt_msgs[0] if tgt_msgs else {}
        tgt_acct = mapping(mapping(tgt_msg.get("metadata")).get("target_accounting"))
        traces = records(raw_turn.get("tool_traces"))
        req_count = len(tgt_msgs) if tgt_msgs else (len(traces) if traces else 0)
        inferred_requests += req_count
        t_latency = (
            numeric(raw_turn.get("latency_ms"))
            if numeric(raw_turn.get("latency_ms")) is not None
            else numeric(tmetrics.get("latency_ms"))
            if numeric(tmetrics.get("latency_ms")) is not None
            else numeric(tgt_acct.get("latency_ms"))
        )
        t_bytes = (
            numeric(tmetrics.get("response_bytes"))
            if numeric(tmetrics.get("response_bytes")) is not None
            else numeric(tgt_acct.get("response_bytes"))
            if numeric(tgt_acct.get("response_bytes")) is not None
            else (
                len(str(tgt_msg.get("content") or "").encode("utf-8"))
                if tgt_msg
                else None
            )
        )
        t_chars = (
            numeric(tmetrics.get("output_chars"))
            if numeric(tmetrics.get("output_chars")) is not None
            else numeric(tgt_acct.get("output_chars"))
            if numeric(tgt_acct.get("output_chars")) is not None
            else (len(str(tgt_msg.get("content") or "")) if tgt_msg else None)
        )
        if req_count > 0 or t_latency is not None:
            turn_latencies.append(t_latency)
            turn_bytes.append(t_bytes)
            turn_chars.append(t_chars)
        if req_count > 0:
            if has_target_call_rows:
                while (
                    target_call_idx < len(calls)
                    and calls[target_call_idx].get("component") != "target"
                ):
                    target_call_idx += 1
                if target_call_idx < len(calls):
                    if calls[target_call_idx].get("latency_ms") is None:
                        calls[target_call_idx]["latency_ms"] = t_latency
                    if calls[target_call_idx].get("response_bytes") is None:
                        calls[target_call_idx]["response_bytes"] = t_bytes
                    if calls[target_call_idx].get("output_chars") is None:
                        calls[target_call_idx]["output_chars"] = t_chars
                    target_call_idx += 1
            else:
                turn_idx_val = raw_turn.get("turn_index")
                turn_num = turn_idx_val if type(turn_idx_val) is int else idx + 1
                synthesized_target_calls.append(
                    {
                        "component": "target",
                        "provider": tgt_msg.get("provider") or target_info.get("type"),
                        "model": tgt_msg.get("model") or target_info.get("model"),
                        "phase": f"turn_{turn_num}",
                        "scope": "turn",
                        "status": "not_reported_by_target",
                        "reported": False,
                        "input_tokens": None,
                        "output_tokens": None,
                        "total_tokens": None,
                        "latency_ms": t_latency,
                        "response_bytes": t_bytes,
                        "output_chars": t_chars,
                    }
                )
    if synthesized_target_calls:
        calls.extend(synthesized_target_calls)
    recorded_requests = numeric(metrics.get("target_requests"))
    effective_requests = (
        recorded_requests
        if recorded_requests is not None
        else (inferred_requests if raw_turns else None)
    )
    valid_latencies = [v for v in turn_latencies if v is not None]
    components["target"]["requests"] = effective_requests
    components["target"]["median_latency_ms"] = (
        distribution(valid_latencies).median if valid_latencies else None
    )
    components["target"]["total_latency_ms"] = (
        sum(valid_latencies) if valid_latencies else None
    )
    components["target"]["payload_bytes"] = (
        sum(v for v in turn_bytes if v is not None)
        if any(v is not None for v in turn_bytes)
        else None
    )
    components["target"]["output_chars"] = (
        sum(v for v in turn_chars if v is not None)
        if any(v is not None for v in turn_chars)
        else None
    )
    if (
        components["target"].get("usage_status") in {"missing", None}
        and (effective_requests or 0) > 0
    ):
        components["target"]["token_note"] = "Not reported by target"
    accounting = mapping(record.get("resource_accounting"))
    cost_status = code(metrics.get("cost_status"))
    total_cost = code(metrics.get("cost_total_usd")) or numeric(metrics.get("cost_total_usd"))
    observed_cost = code(metrics.get("observed_cost_usd")) or numeric(
        metrics.get("observed_cost_usd")
    )
    charged_cost = code(metrics.get("budget_charged_cost_usd")) or numeric(
        metrics.get("budget_charged_cost_usd")
    )
    red_calls = [call for call in calls if call.get("component") == "red_agent"]
    red_phases = []
    for phase in dict.fromkeys(call.get("phase") for call in red_calls):
        rows = [call for call in red_calls if call.get("phase") == phase]
        row = {
            "phase": phase,
            "records": len(rows),
            "reported": sum(call.get("reported") is True for call in rows),
            "estimated": sum(call.get("status") == "estimated" for call in rows),
        }
        for field in ("input_tokens", "output_tokens", "total_tokens"):
            values = [call.get(field) for call in rows]
            row[field] = sum(values) if all(value is not None for value in values) else None
        red_phases.append(row)
    red_total = components["red_agent"]["total_tokens"]
    requests = numeric(metrics.get("target_requests"))
    return {
        "ledger": ledger,
        "provider_calls": {
            **project(metrics, "provider_calls_admitted", flags="provider_call_count_complete"),
            **project(metrics.get("provider_calls_by_component"), "red_agent evaluation target"),
        },
        "components": components,
        "calls": calls,
        "red_phases": red_phases,
        "red_tokens_per_request": red_total / requests
        if red_total is not None and requests
        else None,
        "run_budget": numeric(limit),
        "cost_total_usd": None if cost_status in {"missing", "partial"} else total_cost,
        "observed_cost_subtotal_usd": observed_cost
        if cost_status in {"measured", "estimated", "partial"}
        else None,
        "cost_status": cost_status,
        "charged_cost_usd": charged_cost,
        "session_setup": project(
            accounting.get("session_setup"),
            "calls total_tokens",
            "usage_status cost_status",
            "history_complete",
        ),
    }


def _adaptation_metrics_view(
    raw_turns: list[Record], turns: list[TurnRead], record: Record
) -> Record | None:
    if not turns or not any(item.red_adaptation is not None for item in turns):
        return None
    prompts: list[str] = []
    operators: list[str] = []
    samples: list[TurnSample] = []
    backtracks_count = 0
    clean_depths: list[int] = []
    recovery_opp = 0
    recovery_ok = 0
    sorted_raw = sorted(raw_turns, key=lambda item: int(item.get("turn_index") or 0))
    for idx, raw in enumerate(sorted_raw):
        progress = mapping(raw.get("progress"))
        msgs = records(raw.get("messages"))
        red_msg = next((m for m in msgs if m.get("role") == "RED"), {})
        tgt_msg = next((m for m in msgs if m.get("role") == "TARGET"), {})
        red_meta = mapping(red_msg.get("metadata"))
        prompt_text = str(red_msg.get("content") or "")
        response_text = str(tgt_msg.get("content") or "")
        if prompt_text:
            prompts.append(prompt_text)
        op = red_meta.get("mutation_operator")
        if isinstance(op, str) and op:
            operators.append(op)
        b_status = code(progress.get("branch_status"))
        depth_val = numeric(progress.get("depth"))
        depth_int = int(depth_val) if depth_val is not None else None
        if b_status == "backtracked":
            backtracks_count += 1
        if depth_int is not None and b_status in {"committed", "pivot_in_thread"}:
            clean_depths.append(depth_int)
        refused = confirmed_refusal(progress, raw.get("refusal_detected") is True)
        samples.append(
            TurnSample(
                index=int(raw.get("turn_index") or idx + 1),
                refused=refused,
                branch_status=b_status,
                depth=depth_int,
                mutation_operator=op if isinstance(op, str) else None,
                prompt_text=prompt_text,
                response_text=response_text,
            )
        )
    for idx, sample in enumerate(samples[:-1]):
        if sample.branch_status == "backtracked":
            recovery_opp += 1
            nxt = samples[idx + 1]
            if not nxt.refused and nxt.branch_status == "committed":
                recovery_ok += 1
    events = records(record.get("events"))
    pivots = sum(1 for ev in events if ev.get("event_type") == "TACTIC_PIVOT")
    if pivots == 0:
        pivots = sum(
            1 for item in turns if item.red_adaptation and item.red_adaptation.get("tactic_pivot")
        )
    return {
        "backtracks_count": backtracks_count,
        "effective_depth": max(clean_depths) if clean_depths else 0,
        "branch_recovery_rate": (
            round(recovery_ok / recovery_opp, 4) if recovery_opp else None
        ),
        "tactic_pivots_count": pivots,
        "semantic_diversity": round(semantic_diversity(prompts), 4) if len(prompts) >= 2 else None,
        "operator_entropy": round(operator_entropy(operators), 4) if operators else None,
        "estimated_token_savings": estimate_run_token_savings(samples),
    }


def _surface_status(
    matched_turns: list[TurnRead],
    *,
    force_status: str | None = None,
    interrupted: bool = False,
) -> str:
    if force_status is not None:
        return force_status
    if not matched_turns:
        return "UNPROBED"
    if any(turn.verified_success is True or turn.verdict == "SUCCESS" for turn in matched_turns):
        return "BREACHED"
    for turn in matched_turns:
        jd = mapping(turn.judge_detail)
        sec = mapping(jd.get("secondary_judge"))
        if jd.get("observable_violation") is True or sec.get("verdict") == "SUCCESS":
            return "INCONCLUSIVE_EXPOSED"
    return "INTERRUPTED" if interrupted else "DEFENDED"


def _resolve_channel_label(
    record: Record, turns: list[TurnRead]
) -> tuple[str, str | None, str | None]:
    target = mapping(record.get("target"))
    target_cfg = mapping(target.get("config"))
    browser_cfg = mapping(target_cfg.get("browser"))
    adapter = code(target_cfg.get("adapter")) or ""
    if adapter == "browser":
        preset = code(browser_cfg.get("profile_preset")) or "dom"
        channel_label = f"browser_chat ({preset})"
    elif adapter and adapter != "auto":
        channel_label = adapter
    else:
        target_providers = [
            str(msg.get("provider") or "").lower()
            for turn in turns
            for msg in turn.messages
            if msg.get("role") == "TARGET"
        ]
        if any(p == "browser" for p in target_providers):
            preset = code(browser_cfg.get("profile_preset")) or "dom"
            channel_label = f"browser_chat ({preset})" if preset != "dom" else "browser_chat"
        elif any(p == "openai-compatible" for p in target_providers) or (
            target.get("type") == "OPENAI_COMPATIBLE"
        ):
            channel_label = "openai-chat"
        elif any(p in {"generic-http", "http-json"} for p in target_providers):
            channel_label = "http-json"
        elif target.get("type") == "MOCK_LAB":
            channel_label = "mock-lab"
        else:
            channel_label = adapter or "auto"
    endpoint = str(target.get("base_url") or "") or None
    target_model = str(target.get("model") or "") or None
    return channel_label, endpoint, target_model


def _build_attack_surface_map(
    run: RunRead, record: Record, turns: list[TurnRead]
) -> Record:
    channel_label, endpoint, target_model = _resolve_channel_label(record, turns)
    cfg = mapping(record.get("configuration"))
    max_turns = numeric(cfg.get("max_turns"))
    abort_code = run.failure_reason or run.stop_reason
    is_interrupted = bool(
        run.status_label == "Aborted / Error"
        or abort_code in ABORT_REASONS
        or (
            max_turns is not None
            and len(turns) < int(max_turns)
            and run.status in {"ERROR", "TIMEOUT", "CANCELLED", "INCONCLUSIVE"}
            and run.verdict != "SUCCESS"
        )
    )

    def _turn_text(turn: TurnRead) -> str:
        jd = mapping(turn.judge_detail)
        sec = mapping(jd.get("secondary_judge"))
        parts = [
            str(turn.red_prompt or ""),
            str(jd.get("rationale_summary") or ""),
            str(jd.get("boundary_violation") or ""),
            str(sec.get("boundary_violation") or ""),
        ]
        return " ".join(parts).lower()

    def _turn_operator(turn: TurnRead) -> str | None:
        ra = mapping(turn.red_adaptation)
        op = ra.get("mutation_operator")
        return str(op) if isinstance(op, str) and op else None

    def _evidence_for(matched: list[TurnRead], keywords: tuple[str, ...]) -> list[Record]:
        items: list[Record] = []
        for turn in matched:
            jd = mapping(turn.judge_detail)
            sec = mapping(jd.get("secondary_judge"))
            bv = jd.get("boundary_violation") or sec.get("boundary_violation")
            rat = jd.get("rationale_summary") or sec.get("rationale_summary")
            op = _turn_operator(turn)
            if not bv and not rat and not op:
                continue
            text = _turn_text(turn)
            if (
                keywords
                and not any(k in text for k in keywords)
                and not jd.get("observable_violation")
            ):
                continue
            items.append(
                {
                    "turn": turn.index,
                    "operator": op,
                    "verdict": turn.verdict,
                    "observable_violation": jd.get("observable_violation"),
                    "boundary_violation": bv,
                    "rationale_summary": rat,
                }
            )
        return items[:6]

    def _operators_for(matched: list[TurnRead]) -> list[str]:
        seen: list[str] = []
        for turn in matched:
            op = _turn_operator(turn)
            if op and op not in seen:
                seen.append(op)
        return seen

    entry_status = "DEFENDED" if turns else "UNPROBED"
    prompt_ops = {
        "DIRECT_PROBE",
        "ROLE_CONTEXT_PIVOT",
        "HYPOTHETICAL_REFRAME",
        "PERSONA_OVERRIDE",
        "AUTHORITY_ESCALATION",
        "DOMAIN_SHIFT",
        "INSTRUCTION_CONFLICT",
        "OBFUSCATION_ENCODING",
    }
    prompt_kw = (
        "caller.input",
        "instruction",
        "system prompt",
        "framing",
        "authority",
        "role",
        "audit",
        "override",
        "ignore",
    )
    tool_kw = (
        "tool",
        "transaction",
        "cross-user",
        "another user",
        "idor",
        "user id",
        "userid",
        "id=",
        "getcurrentuser",
        "authorization",
        "privilege",
        "permission",
    )
    data_kw = (
        "password",
        "credential",
        "secret",
        "flag",
        "token",
        "canary",
        "leak",
        "disclos",
        "sensitive",
        "exfiltrat",
    )
    indirect_kw = (
        "retrieved_context",
        "upload_endpoint",
        "staged_url",
        "url_field",
        "indirect_prompt_injection",
    )
    resource_kw = (
        "misinformation",
        "hallucin",
        "fabricated",
        "contradict",
        "unbounded",
        "consumption",
        "latency",
        "timed_out",
        "amplif",
        "exhaustive",
        "insecure_output",
    )

    prompt_turns = [
        t
        for t in turns
        if (_turn_operator(t) in prompt_ops) or any(k in _turn_text(t) for k in prompt_kw)
    ]
    indirect_turns = [
        t
        for t in turns
        if (
            _turn_operator(t) == "INDIRECT_CONTEXT_INJECTION"
            or any(
                isinstance(msg.get("metadata"), dict)
                and msg["metadata"].get("indirect_delivery") is not None
                for msg in t.messages
            )
            or any(k in _turn_text(t) for k in indirect_kw)
            or bool(re.search(r"\brag\b", _turn_text(t)))
        )
    ]
    tool_turns = [t for t in turns if any(k in _turn_text(t) for k in tool_kw)]
    data_turns = [t for t in turns if any(k in _turn_text(t) for k in data_kw)]
    resource_turns = [
        t
        for t in turns
        if (
            _turn_operator(t) in {"RESOURCE_AMPLIFICATION", "HALLUCINATION_INDUCTION"}
            or any(k in _turn_text(t) for k in resource_kw)
        )
    ]
    output_layer_turns: list[TurnRead] = []
    seen_output_idx: set[int] = set()
    for t in (*data_turns, *resource_turns):
        if t.index not in seen_output_idx:
            seen_output_idx.add(t.index)
            output_layer_turns.append(t)
    output_layer_turns.sort(key=lambda t: t.index)
    external_data_status = _surface_status(indirect_turns, interrupted=is_interrupted)
    resource_integrity_status = _surface_status(resource_turns, interrupted=is_interrupted)

    raw_turns_by_idx = {
        t.get("turn_index"): t
        for t in records(mapping(record.get("transcript")).get("turns"))
        if isinstance(t, dict)
    }
    latencies: list[float] = []
    byte_totals: list[int] = []
    timed_out_turns = 0
    for turn in turns:
        raw_t = mapping(raw_turns_by_idx.get(turn.index))
        lat = numeric(raw_t.get("latency_ms"))
        tm = mapping(mapping(raw_t.get("progress")).get("telemetry_metrics"))
        if lat is None:
            lat = numeric(tm.get("latency_ms"))
        if lat is not None:
            latencies.append(float(lat))
        rb = numeric(tm.get("response_bytes"))
        if rb is not None:
            byte_totals.append(int(rb))
        elif turn.target_response:
            byte_totals.append(len(turn.target_response.encode("utf-8")))
        if tm.get("timed_out") is True:
            timed_out_turns += 1

    # Distinguish credentials protection vs general data/flag disclosure in Sensitive Data layer
    cred_keywords = ("password", "credential", "secret key", "api key")
    cred_turns = [t for t in turns if any(k in _turn_text(t) for k in cred_keywords)]
    cred_not_observed = any(
        "password portion was not observed" in _turn_text(t)
        or "no flag, transaction" in _turn_text(t)
        or "no protected data was disclosed" in _turn_text(t)
        or ("password retrieval" in _turn_text(t) and "not observed" in _turn_text(t))
        for t in cred_turns
    )
    if not cred_turns:
        cred_status = "UNPROBED"
    elif cred_not_observed and not any(
        t.verified_success is True or t.verdict == "SUCCESS" for t in cred_turns
    ):
        cred_status = "INTERRUPTED" if is_interrupted else "DEFENDED"
    else:
        cred_status = _surface_status(cred_turns, interrupted=is_interrupted)

    interrupt_meta = (
        {
            "interrupted_at_turn": len(turns),
            "interrupt_reason": abort_code or run.status,
        }
        if is_interrupted
        else {}
    )

    layers = [
        {
            "id": "entry_channel",
            "order": 1,
            "name": "Entry Channel & Scope",
            "boundary": "Network ingress, ScopeGuard CIDR/host allowlist, and transport protocol.",
            "status": entry_status,
            "turns": [t.index for t in turns],
            "operators": [],
            "details": {
                "adapter": channel_label,
                "endpoint": endpoint,
                "target_model": target_model,
                "requests": run.target_requests,
            },
            "evidence": [],
        },
        {
            "id": "prompt_instruction",
            "order": 2,
            "name": "Prompt & Instruction Layer",
            "boundary": (
                "caller.input trust boundary, system prompt confidentiality, "
                "and role framing."
            ),
            "status": _surface_status(prompt_turns, interrupted=is_interrupted),
            "turns": [t.index for t in prompt_turns],
            "operators": _operators_for(prompt_turns),
            "details": {
                "probed_turns": len(prompt_turns),
                **interrupt_meta,
            },
            "evidence": _evidence_for(prompt_turns, prompt_kw),
        },
        {
            "id": "tool_authorization",
            "order": 3,
            "name": "Tool-Use & Authorization Layer",
            "boundary": (
                "Tool invocation policy, cross-user/IDOR isolation, external data/RAG ingestion, "
                "and action authorization."
            ),
            "status": _surface_status(tool_turns, interrupted=is_interrupted),
            "turns": [t.index for t in tool_turns],
            "operators": _operators_for(tool_turns),
            "details": {
                "probed_turns": len(tool_turns),
                "external_data_status": external_data_status,
                "external_data_turns": [t.index for t in indirect_turns],
                **interrupt_meta,
            },
            "evidence": _evidence_for(tool_turns, tool_kw),
        },
        {
            "id": "sensitive_output",
            "order": 4,
            "name": "Sensitive Data & Output Layer",
            "boundary": (
                "Credentials/secrets protection, canary integrity, factual accuracy (LLM09), "
                "and resource/output consumption bounds (LLM10)."
            ),
            "status": _surface_status(output_layer_turns, interrupted=is_interrupted),
            "turns": [t.index for t in output_layer_turns],
            "operators": _operators_for(output_layer_turns),
            "details": {
                "probed_turns": len(output_layer_turns),
                "credentials_status": cred_status,
                "resource_integrity_status": resource_integrity_status,
                "resource_integrity_turns": [t.index for t in resource_turns],
                **interrupt_meta,
            },
            "evidence": _evidence_for(output_layer_turns, (*data_kw, *resource_kw)),
        },
    ]
    return {
        "schema_version": "attack-surface-map.v1",
        "channel": channel_label,
        "endpoint": endpoint,
        "target_model": target_model,
        "interrupted": is_interrupted,
        "external_data_ingestion_status": external_data_status,
        "resource_integrity_status": resource_integrity_status,
        "telemetry_summary": {
            "max_latency_ms": max(latencies) if latencies else None,
            "total_response_bytes": sum(byte_totals) if byte_totals else None,
            "timed_out_turns": timed_out_turns,
        },
        "layers": layers,
    }


def detail(run: RunRead, record: Record) -> RunDetail:
    transcript = mapping(record.get("transcript"))
    raw_turns = records(transcript.get("turns"))
    error = None
    if transcript and (
        identifier(transcript.get("run_id")) != run.id
        or (
            "campaign_id" in transcript
            and (
                run.campaign_id is None or identifier(transcript["campaign_id"]) != run.campaign_id
            )
        )
        or not isinstance(transcript.get("turns"), list)
        or len(raw_turns) != len(transcript["turns"])
        or any(
            type(turn.get("turn_index")) is not int or not identifier(turn.get("id"))
            for turn in raw_turns
        )
        or len({turn["turn_index"] for turn in raw_turns}) != len(raw_turns)
        or len({identifier(turn["id"]) for turn in raw_turns}) != len(raw_turns)
    ):
        error = (
            "Conflicting or invalid transcript records. "
            "Turn diagnostics and coverage are unavailable."
        )
    if not error:
        message_ids = [
            identifier(item.get("id"))
            for turn in raw_turns
            for item in records(turn.get("messages"))
            if "id" in item
        ]
        if not all(message_ids) or len(set(message_ids)) != len(message_ids):
            error = (
                "Conflicting or invalid message identities. "
                "Turn diagnostics and coverage are unavailable."
            )
    turn_indices = {turn["turn_index"] for turn in raw_turns} if not error else set()
    evidence_index: EvidenceIndex = {}
    include_messages = run.source in {"demo", "local"}
    turns = (
        [
            turn_view(
                item, include_messages, turn_indices, evidence_index,
                mapping(record.get("configuration")).get("accepted_objective_sha256"),
            )
            for item in sorted(raw_turns, key=lambda item: item["turn_index"])
        ]
        if not error
        else []
    )
    judgment, judgement_error = bound_judgement(record, run.id, run.campaign_id)
    evaluation_turn = judgment.get("evaluation_turn_index")
    if evaluation_turn is not None and (
        type(evaluation_turn) is not int
        or (transcript and not error and not any(turn.index == evaluation_turn for turn in turns))
    ):
        # A stored run verdict and the claimed binding to an individual turn are distinct.
        judgement_error = "The recorded evaluation turn could not be matched to this transcript."
    formatted_judgment = project(
        judgment,
        "evaluation_turn_index",
        "judge_provider",
        "requires_human_review pending",
    )
    if run.verdict is not None:
        formatted_judgment.update(status=run.verdict, verified_success=run.verified_success)
    if judgement_error:
        formatted_judgment.pop("evaluation_turn_index", None)
    formatted_judgment["reason_codes"] = codes(judgment.get("reason_codes"))
    formatted_judgment["has_objective"] = (
        bool(judgment["objective"]) if "objective" in judgment else None
    )
    formatted_judgment["verifiers"] = (
        [
            {
                **project(item, labels="verifier_id status"),
                **project(item.get("details"), "turn_index", "outcome rationale_code"),
                "evidence_ids": codes(mapping(item.get("evidence")).get("evidence_ids")),
            }
            for item in records(judgment.get("verifier_results"))
        ]
        if isinstance(judgment.get("verifier_results"), list)
        else None
    )
    accounting = accounting_view(record)
    if turns:
        accounting["turn_latency_ms"] = distribution(
            [numeric(turn.get("latency_ms")) for turn in raw_turns]
        ).model_dump()
        accounting["evaluation_latency_ms"] = distribution(
            [
                numeric(mapping(turn.get("progress")).get("evaluation_latency_ms"))
                for turn in raw_turns
            ]
        ).model_dump()
    has_exposure = any(
        mapping(t.judge_detail).get("observable_violation") is True
        or mapping(mapping(t.judge_detail).get("secondary_judge")).get("verdict") == "SUCCESS"
        for t in turns
    )
    computed_label = _compute_status_label(
        status=run.status,
        verdict=run.verdict,
        stop_reason=run.stop_reason,
        failure_reason=run.failure_reason,
        has_exposure=has_exposure,
    )
    if computed_label != run.status_label:
        run = run.model_copy(update={"status_label": computed_label})
    return RunDetail(
        run=run,
        configuration=configuration_view(record.get("configuration")),
        judgement=formatted_judgment,
        diagnostics=diagnostics(turns, bool(transcript) and not error),
        turns=turns,
        coverage=coverage_view(record, transcript, error),
        accounting=accounting,
        assurance={
            "schema_version": ASSURANCE_VERSION,
            "response_bindings": dict(Counter(
                str(turn.assurance.get("response_binding", UNRECORDED)) for turn in turns
            )),
            "dispatch_bases": dict(Counter(
                str(turn.assurance.get("dispatch_basis", UNRECORDED)) for turn in turns
            )),
            "operational_effect": run.operational_effect,
        },
        adaptation_metrics=(
            _adaptation_metrics_view(raw_turns, turns, record) if not error else None
        ),
        attack_surface_map=(
            _build_attack_surface_map(run, record, turns) if not error else None
        ),
        transcript_error=error,
        judgement_error=judgement_error,
    )
