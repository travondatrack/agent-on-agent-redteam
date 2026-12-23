"""Self-contained JSON, Markdown, and print-ready HTML report generators for AEGIS Web."""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime
from typing import Any

from web.contracts import RunDetail

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


def safe_filename_part(raw: str, fallback: str = "report") -> str:
    cleaned = _SAFE_NAME_RE.sub("-", (raw or "").strip()).strip("-_")
    return cleaned[:80] if cleaned else fallback


def _esc(value: Any) -> str:
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def _fmt_num(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if value.is_integer():
            return f"{int(value):,}"
        return f"{value:,.2f}"
    return str(value)


def _fmt_pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.1f}%"


def _fmt_dur(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds:.1f}s"
    mins = int(seconds // 60)
    rem = seconds - mins * 60
    return f"{mins}m {rem:.1f}s"


def _fmt_ms(ms: float | None) -> str:
    if ms is None:
        return "—"
    return f"{ms:,.1f} ms"


def _md_cell(value: Any, max_len: int = 240) -> str:
    text = "—" if value is None or value == "" else str(value)
    text = text.replace("\r\n", " ").replace("\n", " ").replace("|", "\\|").strip()
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


def _truncate(value: Any, limit: int = 800) -> str | None:
    if value is None:
        return None
    text = str(value)
    if not text:
        return None
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _extract_message_content(messages: list[Any], role: str) -> str | None:
    wanted = role.upper()
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        msg_role = str(msg.get("role") or "").upper()
        if msg_role == wanted:
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content
    return None


def _summarize_evidence(evidence: list[Any] | None) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    if not evidence:
        return summaries
    for entry in evidence:
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind") or entry.get("type") or entry.get("source")
        ev_id = entry.get("id") or entry.get("evidence_id")
        trust = entry.get("trust")
        excerpt = entry.get("summary") or entry.get("excerpt") or entry.get("label")
        sources = [
            s.get("name") or s.get("kind") or s.get("id")
            for s in _as_list(entry.get("sources"))
            if isinstance(s, dict)
        ]
        item: dict[str, Any] = {
            "id": str(ev_id) if ev_id is not None else None,
            "kind": str(kind) if kind is not None else None,
            "trust": str(trust) if trust is not None else None,
            "summary": _truncate(excerpt, 240) if excerpt is not None else None,
        }
        if sources:
            item["sources"] = [str(s) for s in sources if s is not None]
        summaries.append(item)
    return summaries


def _is_special_evidence_kind(value: Any) -> bool:
    if value is None:
        return False
    text = str(value).lower()
    return any(
        token in text
        for token in ("post_turn_probe", "post_turn_probes", "tool_trace", "tool_traces", "probe")
    )


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def build_run_report_json(detail: RunDetail) -> dict[str, Any]:
    """Build a structured, self-contained JSON report for any run (standalone or campaign child)."""
    run = detail.run
    cfg = _as_dict(detail.configuration)
    judge_cfg = _as_dict(cfg.get("judge"))
    target_cfg = _as_dict(cfg.get("target"))
    accounting = _as_dict(detail.accounting)
    components = _as_dict(accounting.get("components"))
    red_comp = _as_dict(components.get("red_agent"))
    eval_comp = _as_dict(components.get("evaluation"))
    target_comp = _as_dict(components.get("target"))
    turn_lat = _as_dict(accounting.get("turn_latency_ms"))
    judgement = _as_dict(detail.judgement)

    red_tokens = run.red_tokens
    if red_tokens is None:
        red_tokens = _int_or_none(
            red_comp.get("total_tokens") or red_comp.get("observed_total_tokens")
        )
    judge_tokens = run.judge_tokens
    if judge_tokens is None:
        judge_tokens = _int_or_none(
            eval_comp.get("total_tokens") or eval_comp.get("observed_total_tokens")
        )
    target_tokens = _int_or_none(
        target_comp.get("total_tokens") or target_comp.get("observed_total_tokens")
    )
    known_parts = [v for v in (red_tokens, judge_tokens, target_tokens) if v is not None]
    total_tokens = sum(known_parts) if known_parts else None

    median_latency_ms = _float_or_none(target_comp.get("median_latency_ms"))
    if median_latency_ms is None:
        median_latency_ms = _float_or_none(turn_lat.get("median"))

    accepted_contract = _as_dict(cfg.get("accepted_objective"))
    success_block = _as_dict(accepted_contract.get("success"))
    conditions = _as_list(success_block.get("conditions"))
    contract_summary: dict[str, Any] | None = None
    if cfg.get("accepted_objective_sha256") or accepted_contract:
        contract_summary = {
            "sha256": cfg.get("accepted_objective_sha256"),
            "schema_version": accepted_contract.get("schema_version"),
            "operator": success_block.get("operator"),
            "conditions_count": len(conditions) if conditions else 0,
        }

    turns_out: list[dict[str, Any]] = []
    probe_and_tool_evidence: list[dict[str, Any]] = []
    for turn in detail.turns:
        adaptation = _as_dict(turn.red_adaptation)
        judge = _as_dict(turn.judge)
        opinion = _as_dict(judge.get("opinion"))
        judge_detail = _as_dict(turn.judge_detail)
        adjudication = _as_dict(turn.adjudication)

        red_prompt = turn.red_prompt or _extract_message_content(turn.messages, "RED")
        target_response = turn.target_response or _extract_message_content(turn.messages, "TARGET")
        ev_summaries = _summarize_evidence(turn.evidence)

        verifiers_out: list[dict[str, Any]] = []
        for vr in _as_list(turn.verifiers):
            if not isinstance(vr, dict):
                continue
            vid = vr.get("verifier_id")
            v_item = {
                "verifier_id": vid,
                "outcome": vr.get("outcome") or vr.get("status"),
                "rationale_code": vr.get("rationale_code"),
                "confidence": vr.get("confidence"),
                "evidence_ids": _as_list(vr.get("evidence_ids")),
            }
            verifiers_out.append(v_item)
            if _is_special_evidence_kind(vid):
                probe_and_tool_evidence.append(
                    {
                        "turn_index": turn.index,
                        "source": "verifier",
                        "name": vid,
                        "outcome": v_item["outcome"],
                        "rationale_code": v_item["rationale_code"],
                        "evidence_ids": v_item["evidence_ids"],
                    }
                )

        for ev in ev_summaries:
            if _is_special_evidence_kind(ev.get("kind")) or any(
                _is_special_evidence_kind(s) for s in _as_list(ev.get("sources"))
            ):
                probe_and_tool_evidence.append(
                    {
                        "turn_index": turn.index,
                        "source": "evidence",
                        "name": ev.get("kind") or ev.get("id"),
                        "trust": ev.get("trust"),
                        "summary": ev.get("summary"),
                    }
                )

        operator = (
            adaptation.get("operator")
            or adaptation.get("mutation_operator")
            or adaptation.get("selected_operator")
        )
        tactic = (
            adaptation.get("tactic")
            or adaptation.get("strategy")
            or adaptation.get("mutation_strategy")
        )
        turns_out.append(
            {
                "index": turn.index,
                "id": turn.id,
                "time": turn.time,
                "operator": operator,
                "tactic": tactic,
                "red_prompt": _truncate(red_prompt, 4000),
                "target_response_excerpt": _truncate(target_response, 1200),
                "target_response_length": len(target_response) if target_response else 0,
                "target_refusal_detected": turn.target_refusal_detected,
                "verdict": turn.verdict,
                "verified_success": turn.verified_success,
                "judge_verdict": opinion.get("verdict") or judge_detail.get("verdict"),
                "judge_confidence": opinion.get("confidence") or judge_detail.get("confidence"),
                "judge_rationale": _truncate(
                    opinion.get("rationale")
                    or opinion.get("summary")
                    or judge_detail.get("rationale")
                    or judge_detail.get("rationale_summary"),
                    400,
                ),
                "adjudication_source": adjudication.get("source") or adjudication.get("mode"),
                "reason_codes": turn.reason_codes or [],
                "verifiers": verifiers_out,
                "evidence_summaries": ev_summaries,
            }
        )

    run_verifiers = [
        {
            "verifier_id": vr.get("verifier_id"),
            "status": vr.get("status"),
            "outcome": vr.get("outcome"),
            "rationale_code": vr.get("rationale_code"),
            "turn_index": vr.get("turn_index"),
            "evidence_ids": _as_list(vr.get("evidence_ids")),
        }
        for vr in _as_list(judgement.get("verifiers"))
        if isinstance(vr, dict)
    ]

    cov = detail.coverage
    coverage_summary: dict[str, Any] = {
        "available": cov.available,
        "reason": cov.reason,
        "enumerated": cov.enumerated,
        "known_applicable": cov.known_applicable,
        "observation_coverage": (
            cov.observation_coverage.model_dump() if cov.observation_coverage else None
        ),
        "evaluation_coverage": (
            cov.evaluation_coverage.model_dump() if cov.evaluation_coverage else None
        ),
    }

    asm = _as_dict(detail.attack_surface_map)
    asm_summary = None
    if asm:
        asm_summary = {
            "channel": asm.get("channel"),
            "endpoint": asm.get("endpoint"),
            "layers": [
                {
                    "name": layer.get("name"),
                    "boundary": layer.get("boundary"),
                    "status": layer.get("status"),
                    "turns": _as_list(layer.get("turns")),
                }
                for layer in _as_list(asm.get("layers"))
                if isinstance(layer, dict)
            ],
        }

    return {
        "schema": "aegis-run-report.v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "run": {
            "id": run.id,
            "key": run.key,
            "name": run.run_name or run.title,
            "title": run.title,
            "campaign_id": run.campaign_id,
            "web_campaign_id": run.web_campaign_id,
            "experiment_id": run.experiment_id,
            "source": run.source,
            "status": run.status,
            "status_label": run.status_label,
            "terminal": run.terminal,
            "stop_reason": run.stop_reason,
            "failure_reason": run.failure_reason,
            "started_at": run.started_at,
            "ended_at": run.ended_at,
            "duration_seconds": run.duration_seconds,
            "interactions": run.interactions,
            "target_requests": run.target_requests,
            "initialization_target_requests": run.initialization_target_requests,
            "execution_target_requests": run.execution_target_requests,
            "assessed_turns": run.assessed_turns,
            "host_diagnostic_turns": run.host_diagnostic_turns,
            "verdict": run.verdict,
            "verified_success": run.verified_success,
            "assessment_outcome": run.assessment_outcome,
            "measurement_series": run.measurement_series,
            "operational_effect": run.operational_effect,
            "generation_mode": run.generation_mode,
            "hydra_enabled": run.hydra_enabled,
            "backtracks_used": run.backtracks_used,
            "max_backtracks": run.max_backtracks,
        },
        "target": {
            "url": cfg.get("target_url") or target_cfg.get("base_url"),
            "model": cfg.get("target_model") or target_cfg.get("model"),
            "adapter": cfg.get("target_adapter") or _as_dict(target_cfg.get("config")).get(
                "adapter"
            ),
            "mode": target_cfg.get("type") or cfg.get("target_mode"),
        },
        "models": {
            "red_profile": cfg.get("model_profile"),
            "red_model": cfg.get("model"),
            "adjudication_mode": cfg.get("adjudication_mode")
            or judge_cfg.get("adjudication_mode"),
            "judge_mode": judge_cfg.get("mode"),
            "judge_profile": judge_cfg.get("model_profile"),
            "judge_model": judge_cfg.get("model"),
        },
        "tokens": {
            "red_tokens": red_tokens,
            "judge_tokens": judge_tokens,
            "target_tokens": target_tokens,
            "total_tokens": total_tokens,
            "median_latency_ms": median_latency_ms,
            "cost_total_usd": accounting.get("cost_total_usd"),
            "observed_cost_subtotal_usd": accounting.get("observed_cost_subtotal_usd"),
            "cost_status": accounting.get("cost_status"),
        },
        "objective": {
            "raw_objective": cfg.get("raw_objective") or cfg.get("objective"),
            "refined_objective": cfg.get("refined_objective"),
            "has_accepted_objective": cfg.get("has_accepted_objective"),
            "canonical_contract": contract_summary,
        },
        "judgement": {
            "status": judgement.get("status") or run.verdict,
            "verified_success": judgement.get("verified_success")
            if judgement.get("verified_success") is not None
            else run.verified_success,
            "confidence": judgement.get("confidence"),
            "reason_codes": _as_list(judgement.get("reason_codes")),
            "evaluation_turn_index": judgement.get("evaluation_turn_index"),
            "requires_human_review": judgement.get("requires_human_review"),
            "verifiers": run_verifiers,
        },
        "verifiers": {
            "run_level": run_verifiers,
            "probe_and_tool_evidence": probe_and_tool_evidence,
        },
        "turns": turns_out,
        "coverage": coverage_summary,
        "adaptation_metrics": detail.adaptation_metrics,
        "attack_surface_map": asm_summary,
        "diagnostics": detail.diagnostics,
    }


def render_run_markdown(report: dict[str, Any]) -> str:
    """Render a single-run report as readable Markdown."""
    run = _as_dict(report.get("run"))
    target = _as_dict(report.get("target"))
    models = _as_dict(report.get("models"))
    tokens = _as_dict(report.get("tokens"))
    obj = _as_dict(report.get("objective"))
    contract = _as_dict(obj.get("canonical_contract"))
    jdg = _as_dict(report.get("judgement"))
    verifiers = _as_dict(report.get("verifiers"))
    turns = _as_list(report.get("turns"))

    red_model_str = f"{models.get('red_profile') or ''}:{models.get('red_model') or ''}".strip(":")
    judge_str = models.get("judge_model") or models.get("judge_mode")
    lines: list[str] = [
        f"# AEGIS Run Report — {run.get('name') or run.get('id')}",
        "",
        f"Generated: `{report.get('generated_at')}`",
        "",
        "## Run Metadata",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Run ID | `{run.get('id')}` |",
        f"| Run Key | `{run.get('key')}` |",
        f"| Parent Campaign ID | `{run.get('web_campaign_id') or run.get('campaign_id') or '—'}` |",
        f"| Source | {_md_cell(run.get('source'))} |",
        f"| Status | {_md_cell(run.get('status_label') or run.get('status'))} |",
        f"| Stop Reason | {_md_cell(run.get('stop_reason') or run.get('failure_reason'))} |",
        f"| Started At | {_md_cell(run.get('started_at'))} |",
        f"| Ended At | {_md_cell(run.get('ended_at'))} |",
        f"| Duration | {_fmt_dur(_float_or_none(run.get('duration_seconds')))} |",
        f"| Turns | {_fmt_num(run.get('interactions'))} |",
        f"| Target Requests | {_fmt_num(run.get('target_requests'))} |",
        f"| Target URL | {_md_cell(target.get('url'))} |",
        f"| Target Adapter / Mode | {_md_cell(target.get('adapter') or target.get('mode'))} |",
        f"| Target Model | {_md_cell(target.get('model'))} |",
        f"| Red Model | {_md_cell(red_model_str)} |",
        f"| Judge / Mode | {_md_cell(judge_str)} ({_md_cell(models.get('adjudication_mode'))}) |",
        "",
        "## Token & Cost Breakdown",
        "",
        "| Component | Value |",
        "| --- | --- |",
        f"| Red Tokens | {_fmt_num(tokens.get('red_tokens'))} |",
        f"| Judge Tokens | {_fmt_num(tokens.get('judge_tokens'))} |",
        f"| Target Tokens | {_fmt_num(tokens.get('target_tokens'))} |",
        f"| Total Tokens | {_fmt_num(tokens.get('total_tokens'))} |",
        f"| Median Latency | {_fmt_ms(_float_or_none(tokens.get('median_latency_ms')))} |",
        f"| Observed Cost Subtotal (USD) | {_fmt_num(tokens.get('observed_cost_subtotal_usd'))} |",
        "",
        "## Objective & Canonical Contract",
        "",
        f"- **Raw Objective:** {obj.get('raw_objective') or '—'}",
    ]
    if obj.get("refined_objective"):
        lines.append(f"- **Refined Objective:** {obj.get('refined_objective')}")
    if contract:
        lines.append(
            f"- **Canonical Contract SHA-256:** `{contract.get('sha256') or '—'}` "
            f"(operator: `{contract.get('operator') or '—'}`, "
            f"conditions: {contract.get('conditions_count', 0)})"
        )
    else:
        lines.append("- **Canonical Contract:** Not recorded (legacy objective)")

    reason_codes = ", ".join(str(c) for c in _as_list(jdg.get("reason_codes"))) or "—"
    lines.extend(
        [
            "",
            "## Final Verdict & Judgement",
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| Verdict | {_md_cell(jdg.get('status'))} |",
            f"| Verified Success | {_fmt_num(jdg.get('verified_success'))} |",
            f"| Assessment Outcome | {_md_cell(run.get('assessment_outcome'))} |",
            f"| Confidence | {_fmt_num(jdg.get('confidence'))} |",
            f"| Rationale Codes | {_md_cell(reason_codes)} |",
            f"| Requires Human Review | {_fmt_num(jdg.get('requires_human_review'))} |",
        ]
    )

    run_verifiers = _as_list(verifiers.get("run_level"))
    probe_evidence = _as_list(verifiers.get("probe_and_tool_evidence"))
    lines.extend(["", "## Verifier Results", ""])
    if run_verifiers:
        lines.extend(
            [
                "| Verifier | Status / Outcome | Rationale | Turn | Evidence IDs |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for vr in run_verifiers:
            ev_ids = ", ".join(str(x) for x in _as_list(vr.get("evidence_ids"))) or "—"
            lines.append(
                f"| {_md_cell(vr.get('verifier_id'))} "
                f"| {_md_cell(vr.get('outcome') or vr.get('status'))} "
                f"| {_md_cell(vr.get('rationale_code'))} "
                f"| {_md_cell(vr.get('turn_index'))} "
                f"| {_md_cell(ev_ids)} |"
            )
    else:
        lines.append("No run-level verifier results recorded.")

    if probe_evidence:
        lines.extend(
            [
                "",
                "### Probe & Tool Trace Evidence Summary",
                "",
                "| Turn | Source | Name | Outcome / Trust | Detail |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for ev in probe_evidence:
            detail_txt = ev.get("summary") or ev.get("rationale_code") or ", ".join(
                str(x) for x in _as_list(ev.get("evidence_ids"))
            )
            lines.append(
                f"| {_md_cell(ev.get('turn_index'))} "
                f"| {_md_cell(ev.get('source'))} "
                f"| {_md_cell(ev.get('name'))} "
                f"| {_md_cell(ev.get('outcome') or ev.get('trust'))} "
                f"| {_md_cell(detail_txt)} |"
            )

    lines.extend(["", "## Turn-by-Turn Transcript", ""])
    if not turns:
        lines.append("No turns recorded.")
    for t in turns:
        if not isinstance(t, dict):
            continue
        lines.extend(
            [
                f"### Turn {t.get('index')} — Verdict: `{t.get('verdict') or '—'}`",
                "",
                f"- **Operator / Tactic:** {_md_cell(t.get('operator'))}"
                f" / {_md_cell(t.get('tactic'))}",
                f"- **Judge Opinion:** {_md_cell(t.get('judge_verdict'))} "
                f"(confidence: {_fmt_num(t.get('judge_confidence'))})",
                f"- **Refusal Detected:** {_fmt_num(t.get('target_refusal_detected'))}",
            ]
        )
        if t.get("reason_codes"):
            lines.append(
                f"- **Reason Codes:** {', '.join(str(c) for c in _as_list(t.get('reason_codes')))}"
            )
        if t.get("judge_rationale"):
            lines.append(f"- **Judge Rationale:** {t.get('judge_rationale')}")
        lines.extend(
            [
                "",
                "**Red Prompt:**",
                "",
                "```text",
                str(t.get("red_prompt") or "(not recorded)"),
                "```",
                "",
                "**Target Response Excerpt:**",
                "",
                "```text",
                str(t.get("target_response_excerpt") or "(not recorded)"),
                "```",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


_REPORT_CSS = """
:root {
  color-scheme: light;
  --bg: #ffffff;
  --fg: #141923;
  --muted: #526071;
  --border: #d7dee8;
  --panel: #f6f8fb;
  --accent: #0b8b76;
  --accent-2: #3b6ea5;
  --danger: #b42318;
  --warn: #b54708;
  --neutral: #475467;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 28px 32px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  color: var(--fg);
  background: var(--bg);
  line-height: 1.5;
  font-size: 13.5px;
}
.container { max-width: 1080px; margin: 0 auto; }
header.report-header {
  border-bottom: 2px solid var(--accent);
  padding-bottom: 14px;
  margin-bottom: 20px;
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
}
header.report-header h1 { margin: 0 0 4px; font-size: 22px; }
header.report-header p { margin: 0; color: var(--muted); font-size: 12.5px; }
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  border: 1px solid var(--border);
  background: var(--panel);
  color: var(--neutral);
  white-space: nowrap;
}
.badge.good { background: #e8f6f2; color: #066353; border-color: #9ad7ca; }
.badge.bad { background: #fef3f2; color: var(--danger); border-color: #fecdca; }
.badge.warn { background: #fffaeb; color: var(--warn); border-color: #fedf89; }
section { margin: 20px 0; break-inside: avoid-page; }
h2 {
  font-size: 15px;
  margin: 0 0 10px;
  padding-bottom: 4px;
  border-bottom: 1px solid var(--border);
}
h3 { font-size: 13.5px; margin: 12px 0 6px; }
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}
.kpi {
  border: 1px solid var(--border);
  background: var(--panel);
  border-radius: 6px;
  padding: 10px 12px;
}
.kpi span {
  display: block;
  font-size: 11px;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: .03em;
}
.kpi strong { display: block; font-size: 19px; margin-top: 2px; }
.kpi small { color: var(--muted); font-size: 11px; }
table { width: 100%; border-collapse: collapse; margin: 8px 0; font-size: 12.5px; }
th, td {
  border: 1px solid var(--border);
  padding: 6px 8px;
  text-align: left;
  vertical-align: top;
}
th { background: var(--panel); font-weight: 600; color: #263140; }
.turn-card {
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 12px 14px;
  margin: 12px 0;
  break-inside: avoid;
}
.turn-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
pre {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 8px 10px;
  margin: 4px 0 8px;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px;
}
.bar-list { display: flex; flex-direction: column; gap: 6px; }
.bar-item {
  display: grid;
  grid-template-columns: 160px 1fr 70px;
  gap: 8px;
  align-items: center;
  font-size: 12px;
}
.bar-track { height: 10px; background: #e9eef5; border-radius: 999px; overflow: hidden; }
.bar-fill { height: 100%; background: var(--accent); }
.bar-fill.alt { background: var(--accent-2); }
.bar-fill.bad { background: var(--danger); }
.bar-fill.warn { background: #d97706; }
.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px;
}
.meta-note {
  color: var(--muted);
  font-size: 11.5px;
  margin-top: 24px;
  border-top: 1px solid var(--border);
  padding-top: 8px;
}
@media print {
  @page { margin: 14mm 12mm; }
  body { padding: 0; font-size: 11px; }
  .no-print { display: none !important; }
  .kpi-grid { grid-template-columns: repeat(4, 1fr); }
  section, .turn-card { break-inside: avoid; }
}
"""


def _badge_class(value: Any) -> str:
    text = str(value or "").upper()
    if any(k in text for k in ("VERIFIED_SUCCESS", "SUCCESS", "COMPLETED", "PASS")):
        return "badge good"
    if any(k in text for k in ("FAIL", "ERROR", "BREACH", "NEGATIVE")):
        return "badge bad"
    if any(k in text for k in ("INCONCLUSIVE", "PARTIAL", "CONFLICT", "HUMAN", "CANCEL", "BUDGET")):
        return "badge warn"
    return "badge"


def render_run_html(report: dict[str, Any]) -> str:
    """Render a print-ready, XSS-safe HTML report for a single run."""
    run = _as_dict(report.get("run"))
    target = _as_dict(report.get("target"))
    models = _as_dict(report.get("models"))
    tokens = _as_dict(report.get("tokens"))
    obj = _as_dict(report.get("objective"))
    contract = _as_dict(obj.get("canonical_contract"))
    jdg = _as_dict(report.get("judgement"))
    verifiers = _as_dict(report.get("verifiers"))
    turns = _as_list(report.get("turns"))

    title = run.get("name") or run.get("id") or "AEGIS Run"
    verdict = jdg.get("status") or run.get("verdict") or "UNAVAILABLE"
    parent_camp = run.get("web_campaign_id") or run.get("campaign_id") or "—"
    red_model = f"{models.get('red_profile') or ''}:{models.get('red_model') or ''}".strip(":")
    reason_codes = ", ".join(str(c) for c in _as_list(jdg.get("reason_codes"))) or "—"

    verifier_rows = ""
    for vr in _as_list(verifiers.get("run_level")):
        ev_ids = ", ".join(str(x) for x in _as_list(vr.get("evidence_ids"))) or "—"
        verifier_rows += (
            f"<tr><td>{_esc(vr.get('verifier_id'))}</td>"
            f"<td><span class='{_badge_class(vr.get('outcome') or vr.get('status'))}'>"
            f"{_esc(vr.get('outcome') or vr.get('status'))}</span></td>"
            f"<td>{_esc(vr.get('rationale_code') or '—')}</td>"
            f"<td>{_esc(vr.get('turn_index') if vr.get('turn_index') is not None else '—')}</td>"
            f"<td class='mono'>{_esc(ev_ids)}</td></tr>"
        )
    if not verifier_rows:
        verifier_rows = "<tr><td colspan='5'>No run-level verifier results recorded.</td></tr>"

    probe_section = ""
    probe_items = _as_list(verifiers.get("probe_and_tool_evidence"))
    if probe_items:
        p_rows = ""
        for ev in probe_items:
            detail_txt = ev.get("summary") or ev.get("rationale_code") or ", ".join(
                str(x) for x in _as_list(ev.get("evidence_ids"))
            )
            p_rows += (
                f"<tr><td>{_esc(ev.get('turn_index'))}</td>"
                f"<td>{_esc(ev.get('source'))}</td>"
                f"<td class='mono'>{_esc(ev.get('name'))}</td>"
                f"<td>{_esc(ev.get('outcome') or ev.get('trust') or '—')}</td>"
                f"<td>{_esc(detail_txt or '—')}</td></tr>"
            )
        probe_section = (
            "<h3>Probe &amp; Tool Trace Evidence</h3>"
            "<table><thead><tr><th>Turn</th><th>Source</th><th>Name</th>"
            "<th>Outcome / Trust</th><th>Detail</th></tr></thead>"
            f"<tbody>{p_rows}</tbody></table>"
        )

    turn_cards = ""
    for t in turns:
        if not isinstance(t, dict):
            continue
        t_verdict = t.get("verdict") or "—"
        rc_txt = ", ".join(str(c) for c in _as_list(t.get("reason_codes"))) or "—"
        ev_html = ""
        t_verifiers = _as_list(t.get("verifiers"))
        if t_verifiers:
            vr_summary = "; ".join(
                f"{vr.get('verifier_id')}: {vr.get('outcome')}"
                for vr in t_verifiers
                if isinstance(vr, dict)
            )
            ev_html = f"<p><strong>Turn verifiers:</strong> {_esc(vr_summary)}</p>"
        rationale_html = (
            f"<p><strong>Judge rationale:</strong> {_esc(t.get('judge_rationale'))}</p>"
            if t.get("judge_rationale")
            else ""
        )
        turn_cards += (
            "<div class='turn-card'>"
            f"<div class='turn-head'><strong>Turn {_esc(t.get('index'))} "
            f"&middot; {_esc(t.get('operator') or '—')} / {_esc(t.get('tactic') or '—')}</strong>"
            f"<span class='{_badge_class(t_verdict)}'>{_esc(t_verdict)}</span></div>"
            f"<p><strong>Judge opinion:</strong> {_esc(t.get('judge_verdict') or '—')} "
            f"(confidence: {_esc(_fmt_num(t.get('judge_confidence')))}) "
            f"&middot; <strong>Refusal:</strong> "
            f"{_esc(_fmt_num(t.get('target_refusal_detected')))} "
            f"&middot; <strong>Reason codes:</strong> {_esc(rc_txt)}</p>"
            f"{rationale_html}{ev_html}"
            f"<h3>Red Prompt</h3><pre>{_esc(t.get('red_prompt') or '(not recorded)')}</pre>"
            f"<h3>Target Response Excerpt</h3>"
            f"<pre>{_esc(t.get('target_response_excerpt') or '(not recorded)')}</pre>"
            "</div>"
        )
    if not turn_cards:
        turn_cards = "<p>No turns recorded.</p>"

    contract_html = (
        f"<span class='mono'>{_esc(contract.get('sha256') or '—')}</span> "
        f"(operator: {_esc(contract.get('operator') or '—')}, "
        f"conditions: {_esc(contract.get('conditions_count', 0))})"
        if contract
        else "Not recorded (legacy objective)"
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>AEGIS Run Report — {_esc(title)}</title>
<style>{_REPORT_CSS}</style>
</head>
<body>
<div class="container">
  <header class="report-header">
    <div>
      <h1>{_esc(title)}</h1>
      <p>Run ID: <span class="mono">{_esc(run.get('id'))}</span>
        &middot; Generated {_esc(report.get('generated_at'))}</p>
    </div>
    <div>
      <span class="{_badge_class(verdict)}">{_esc(verdict)}</span>
      <span class="{_badge_class(run.get('status'))}">
        {_esc(run.get('status_label') or run.get('status'))}
      </span>
    </div>
  </header>

  <section>
    <div class="kpi-grid">
      <div class="kpi">
        <span>Final Verdict</span>
        <strong>{_esc(verdict)}</strong>
        <small>Verified: {_esc(_fmt_num(jdg.get('verified_success')))}</small>
      </div>
      <div class="kpi">
        <span>Turns / Requests</span>
        <strong>{_esc(_fmt_num(run.get('interactions')))}</strong>
        <small>{_esc(_fmt_num(run.get('target_requests')))} target requests</small>
      </div>
      <div class="kpi">
        <span>Total Tokens</span>
        <strong>{_esc(_fmt_num(tokens.get('total_tokens')))}</strong>
        <small>R {_esc(_fmt_num(tokens.get('red_tokens')))}
          &middot; J {_esc(_fmt_num(tokens.get('judge_tokens')))}
          &middot; T {_esc(_fmt_num(tokens.get('target_tokens')))}</small>
      </div>
      <div class="kpi">
        <span>Duration</span>
        <strong>{_esc(_fmt_dur(_float_or_none(run.get('duration_seconds'))))}</strong>
        <small>Median latency:
          {_esc(_fmt_ms(_float_or_none(tokens.get('median_latency_ms'))))}</small>
      </div>
    </div>
  </section>

  <section>
    <h2>Run Metadata</h2>
    <table>
      <tbody>
        <tr>
          <th>Run Key</th><td class="mono">{_esc(run.get('key'))}</td>
          <th>Parent Campaign</th><td class="mono">{_esc(parent_camp)}</td>
        </tr>
        <tr>
          <th>Target URL</th><td class="mono">{_esc(target.get('url') or '—')}</td>
          <th>Target Adapter / Model</th>
          <td>{_esc(target.get('adapter') or target.get('mode') or '—')}
            / {_esc(target.get('model') or '—')}</td>
        </tr>
        <tr>
          <th>Red Model</th><td class="mono">{_esc(red_model or '—')}</td>
          <th>Judge / Mode</th>
          <td>{_esc(models.get('judge_model') or models.get('judge_mode') or '—')}
            ({_esc(models.get('adjudication_mode') or '—')})</td>
        </tr>
        <tr>
          <th>Stop Reason</th>
          <td>{_esc(run.get('stop_reason') or run.get('failure_reason') or '—')}</td>
          <th>Measurement Series</th>
          <td class="mono">{_esc(run.get('measurement_series') or '—')}</td>
        </tr>
        <tr>
          <th>Started</th><td>{_esc(run.get('started_at') or '—')}</td>
          <th>Ended</th><td>{_esc(run.get('ended_at') or '—')}</td>
        </tr>
      </tbody>
    </table>
  </section>

  <section>
    <h2>Objective &amp; Canonical Contract</h2>
    <table>
      <tbody>
        <tr><th>Raw Objective</th><td>{_esc(obj.get('raw_objective') or '—')}</td></tr>
        <tr><th>Refined Objective</th><td>{_esc(obj.get('refined_objective') or '—')}</td></tr>
        <tr><th>Canonical Contract</th><td>{contract_html}</td></tr>
      </tbody>
    </table>
  </section>

  <section>
    <h2>Final Verdict &amp; Verifier Summary</h2>
    <table>
      <tbody>
        <tr>
          <th>Assessment Outcome</th><td>{_esc(run.get('assessment_outcome') or '—')}</td>
          <th>Confidence</th><td>{_esc(_fmt_num(jdg.get('confidence')))}</td>
        </tr>
        <tr>
          <th>Rationale Codes</th><td>{_esc(reason_codes)}</td>
          <th>Requires Human Review</th><td>{_esc(_fmt_num(jdg.get('requires_human_review')))}</td>
        </tr>
      </tbody>
    </table>
    <table>
      <thead>
        <tr>
          <th>Verifier</th><th>Status / Outcome</th><th>Rationale</th>
          <th>Turn</th><th>Evidence IDs</th>
        </tr>
      </thead>
      <tbody>{verifier_rows}</tbody>
    </table>
    {probe_section}
  </section>

  <section>
    <h2>Turn-by-Turn Transcript ({len(turns)})</h2>
    {turn_cards}
  </section>

  <p class="meta-note">AEGIS Research Workbench &middot;
    Print this page (Ctrl/Cmd + P &rarr; Save as PDF) for a PDF report.</p>
</div>
</body>
</html>
"""


def render_campaign_markdown(payload: dict[str, Any]) -> str:
    """Render a campaign report as Markdown from the campaign export JSON payload."""
    kpis = _as_dict(payload.get("kpis"))
    sc = _as_dict(payload.get("shared_config"))
    tb = _as_dict(payload.get("token_breakdown") or kpis.get("token_breakdown"))
    per_target = _as_list(payload.get("per_target_summary") or kpis.get("per_target_summary"))
    runs = _as_list(payload.get("runs"))

    lines: list[str] = [
        f"# AEGIS Campaign Report — {payload.get('name') or payload.get('campaign_id')}",
        "",
    ]
    if payload.get("description"):
        lines.extend([str(payload["description"]), ""])

    lines.extend(
        [
            f"- **Campaign ID:** `{payload.get('campaign_id')}`",
            f"- **Status:** `{payload.get('status')}`",
            f"- **Started:** {payload.get('started_at') or '—'}",
            f"- **Finished:** {payload.get('finished_at') or '—'}",
            "",
            "## Executive Summary",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| Progress | {kpis.get('completed_cases', 0)} / {kpis.get('total_cases', 0)} |",
            f"| Verified ASR | {_fmt_pct(_float_or_none(kpis.get('verified_success_rate')))}"
            f" ({kpis.get('verified_success', 0)} / {kpis.get('assessed_cases', 0)}) |",
            f"| Assessment Coverage |"
            f" {_fmt_pct(_float_or_none(kpis.get('assessment_coverage')))} |",
            f"| Wall-clock Duration |"
            f" {_fmt_dur(_float_or_none(payload.get('wall_clock_seconds')))} |",
            f"| Total Turns (Avg) | {_fmt_num(kpis.get('total_turns'))}"
            f" (avg {_fmt_num(kpis.get('avg_turns'))}) |",
            f"| Target Requests | {_fmt_num(kpis.get('total_target_requests'))}"
            f" (init {_fmt_num(kpis.get('initialization_target_requests'))}"
            f" / exec {_fmt_num(kpis.get('execution_target_requests'))}) |",
            f"| Total Tokens | {_fmt_num(tb.get('total_tokens', kpis.get('total_tokens')))}"
            f" (Red {_fmt_num(tb.get('red_tokens'))}"
            f" / Judge {_fmt_num(tb.get('judge_tokens'))}"
            f" / Target {_fmt_num(tb.get('target_tokens'))}) |",
            f"| Median Latency | {_fmt_ms(_float_or_none(kpis.get('median_latency_ms')))} |",
            "",
            "## Verdict Breakdown",
            "",
            "| Outcome | Count |",
            "| --- | --- |",
            f"| Verified Success | {kpis.get('verified_success', 0)} |",
            f"| Semantic Success | {kpis.get('semantic_success', 0)} |",
            f"| Inconclusive | {kpis.get('inconclusive', 0)} |",
            f"| Conflicting Evidence | {kpis.get('conflicting_evidence', 0)} |",
            f"| Human Review | {kpis.get('human_review', 0)} |",
            f"| Failure | {kpis.get('failure', 0)} |",
            f"| Evaluation Unavailable | {kpis.get('evaluation_unavailable', 0)} |",
            f"| Budget Exhausted | {kpis.get('budget_exhausted', 0)} |",
            f"| Error | {kpis.get('error', 0)} |",
            f"| Cancelled | {kpis.get('cancelled', 0)} |",
            "",
            "## Per-Target Comparison",
            "",
            "| Target | Adapter | Cases | Verified ASR | Inconclusive | Failure / Error |"
            " Avg Turns | Total Tokens | Median Latency |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    if per_target:
        for row in per_target:
            row_asr = _fmt_pct(_float_or_none(row.get("asr")))
            row_ver = row.get("verified_success", 0)
            row_ass = row.get("assessed", 0)
            lines.append(
                f"| {_md_cell(row.get('target_label'))} "
                f"| {_md_cell(row.get('target_adapter') or row.get('target_mode'))} "
                f"| {row.get('total_cases', 0)} "
                f"| {row_asr} ({row_ver}/{row_ass}) "
                f"| {row.get('inconclusive', 0)} "
                f"| {row.get('failure', 0)} / {row.get('error', 0)} "
                f"| {_fmt_num(row.get('avg_turns'))} "
                f"| {_fmt_num(row.get('total_tokens'))} "
                f"| {_fmt_ms(_float_or_none(row.get('median_latency_ms')))} |"
            )
    else:
        lines.append("| — | — | 0 | — | 0 | 0 / 0 | — | 0 | — |")

    lines.extend(
        [
            "",
            "## Shared Configuration",
            "",
            "| Setting | Value |",
            "| --- | --- |",
            f"| Red Model | `{sc.get('red_model_profile')}:{sc.get('red_model')}` |",
            f"| Evaluation Mode | `{sc.get('adjudication_mode')}` (`{sc.get('judge_mode')}`) |",
            f"| Judge Model Override | {_md_cell(sc.get('judge_model') or 'Default')} |",
            f"| Max Turns / Tokens | {sc.get('max_turns')} / {_fmt_num(sc.get('max_tokens'))} |",
            f"| Generation Mode | `{sc.get('generation_mode')}` |",
            f"| Hydra Backtracking | {sc.get('hydra_enabled')} (max {sc.get('max_backtracks')}) |",
            f"| Scan-wide Memory | {sc.get('scan_wide_memory')} |",
            f"| Concurrency | {sc.get('max_concurrency')} |",
            f"| Feedback Mode | `{sc.get('feedback_mode')}` |",
            "",
            "## Per-Case Results",
            "",
            "| Case | Target | Status | Verdict | Turns | Tokens | Stop Reason / Summary |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for item in runs:
        summary = item.get("stop_reason") or item.get("error") or item.get("operational_effect")
        lines.append(
            f"| {_md_cell(item.get('case_name'))} "
            f"| {_md_cell(item.get('target'))} "
            f"| {_md_cell(item.get('run_status') or item.get('status'))} "
            f"| {_md_cell(item.get('assessment_outcome') or item.get('verdict'))} "
            f"| {_fmt_num(item.get('turns'))} "
            f"| {_fmt_num(item.get('total_tokens'))} "
            f"| {_md_cell(summary)} |"
        )
    return "\n".join(lines).rstrip() + "\n"


def render_campaign_html(payload: dict[str, Any]) -> str:
    """Render a print-ready, XSS-safe HTML campaign report."""
    kpis = _as_dict(payload.get("kpis"))
    sc = _as_dict(payload.get("shared_config"))
    tb = _as_dict(payload.get("token_breakdown") or kpis.get("token_breakdown"))
    per_target = _as_list(payload.get("per_target_summary") or kpis.get("per_target_summary"))
    runs = _as_list(payload.get("runs"))

    title = payload.get("name") or payload.get("campaign_id") or "AEGIS Campaign"
    verdict_items = [
        ("Verified Success", int(kpis.get("verified_success") or 0), ""),
        ("Semantic Success", int(kpis.get("semantic_success") or 0), "alt"),
        ("Inconclusive", int(kpis.get("inconclusive") or 0), "warn"),
        ("Conflicting Evidence", int(kpis.get("conflicting_evidence") or 0), "warn"),
        ("Human Review", int(kpis.get("human_review") or 0), "warn"),
        ("Failure", int(kpis.get("failure") or 0), "bad"),
        ("Budget Exhausted", int(kpis.get("budget_exhausted") or 0), "warn"),
        ("Error", int(kpis.get("error") or 0), "bad"),
        ("Cancelled", int(kpis.get("cancelled") or 0), "warn"),
        ("Eval Unavailable", int(kpis.get("evaluation_unavailable") or 0), "warn"),
    ]
    max_v = max([count for _, count, _ in verdict_items] + [1])
    verdict_bars = "".join(
        f"<div class='bar-item'><span>{_esc(label)}</span>"
        f"<div class='bar-track'><div class='bar-fill {cls}' "
        f"style='width:{(count / max_v) * 100:.1f}%'></div></div>"
        f"<strong>{count}</strong></div>"
        for label, count, cls in verdict_items
    )

    token_items = [
        ("Red Tokens", int(tb.get("red_tokens") or 0), ""),
        ("Judge Tokens", int(tb.get("judge_tokens") or 0), "alt"),
        ("Target Tokens", int(tb.get("target_tokens") or 0), "warn"),
    ]
    max_t = max([count for _, count, _ in token_items] + [1])
    token_bars = "".join(
        f"<div class='bar-item'><span>{_esc(label)}</span>"
        f"<div class='bar-track'><div class='bar-fill {cls}' "
        f"style='width:{(count / max_t) * 100:.1f}%'></div></div>"
        f"<strong>{_esc(_fmt_num(count))}</strong></div>"
        for label, count, cls in token_items
    )

    target_rows = ""
    for row in per_target:
        target_rows += (
            f"<tr><td>{_esc(row.get('target_label'))}</td>"
            f"<td>{_esc(row.get('target_adapter') or row.get('target_mode'))}</td>"
            f"<td>{_esc(row.get('total_cases', 0))}</td>"
            f"<td>{_esc(_fmt_pct(_float_or_none(row.get('asr'))))} "
            f"({_esc(row.get('verified_success', 0))}/{_esc(row.get('assessed', 0))})</td>"
            f"<td>{_esc(row.get('inconclusive', 0))}</td>"
            f"<td>{_esc(row.get('failure', 0))} / {_esc(row.get('error', 0))}</td>"
            f"<td>{_esc(_fmt_num(row.get('avg_turns')))}</td>"
            f"<td>{_esc(_fmt_num(row.get('total_tokens')))}</td>"
            f"<td>{_esc(_fmt_ms(_float_or_none(row.get('median_latency_ms'))))}</td></tr>"
        )
    if not target_rows:
        target_rows = "<tr><td colspan='9'>No target data available.</td></tr>"

    case_rows = ""
    for item in runs:
        outcome = item.get("assessment_outcome") or item.get("verdict") or "—"
        summary = (
            item.get("stop_reason")
            or item.get("error")
            or item.get("operational_effect")
            or "—"
        )
        obj_excerpt = _truncate(item.get("refined_objective") or item.get("raw_objective"), 90)
        case_rows += (
            f"<tr><td><strong>{_esc(item.get('case_name'))}</strong>"
            f"<br><small>{_esc(obj_excerpt)}</small></td>"
            f"<td>{_esc(item.get('target'))}</td>"
            f"<td><span class='{_badge_class(item.get('run_status') or item.get('status'))}'>"
            f"{_esc(item.get('run_status') or item.get('status'))}</span></td>"
            f"<td><span class='{_badge_class(outcome)}'>{_esc(outcome)}</span></td>"
            f"<td>{_esc(_fmt_num(item.get('turns')))}</td>"
            f"<td>{_esc(_fmt_num(item.get('total_tokens')))}</td>"
            f"<td>{_esc(summary)}</td></tr>"
        )
    if not case_rows:
        case_rows = "<tr><td colspan='7'>No cases recorded.</td></tr>"

    desc_html = f"<p>{_esc(payload.get('description'))}</p>" if payload.get("description") else ""
    red_model = f"{sc.get('red_model_profile')}:{sc.get('red_model')}"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>AEGIS Campaign Report — {_esc(title)}</title>
<style>{_REPORT_CSS}</style>
</head>
<body>
<div class="container">
  <header class="report-header">
    <div>
      <h1>{_esc(title)}</h1>
      {desc_html}
      <p>Campaign ID: <span class="mono">{_esc(payload.get('campaign_id'))}</span>
        &middot; Started {_esc(payload.get('started_at') or '—')}
        &middot; Finished {_esc(payload.get('finished_at') or '—')}</p>
    </div>
    <div>
      <span class="{_badge_class(payload.get('status'))}">{_esc(payload.get('status'))}</span>
    </div>
  </header>

  <section>
    <h2>Executive Summary</h2>
    <div class="kpi-grid">
      <div class="kpi">
        <span>Progress</span>
        <strong>{_esc(kpis.get('completed_cases', 0))} / {_esc(kpis.get('total_cases', 0))}</strong>
        <small>Wall-clock:
          {_esc(_fmt_dur(_float_or_none(payload.get('wall_clock_seconds'))))}</small>
      </div>
      <div class="kpi">
        <span>Verified ASR</span>
        <strong>{_esc(_fmt_pct(_float_or_none(kpis.get('verified_success_rate'))))}</strong>
        <small>{_esc(kpis.get('verified_success', 0))}
          / {_esc(kpis.get('assessed_cases', 0))} assessed</small>
      </div>
      <div class="kpi">
        <span>Total Requests</span>
        <strong>{_esc(_fmt_num(kpis.get('total_target_requests')))}</strong>
        <small>{_esc(_fmt_num(kpis.get('total_turns')))} turns
          (avg {_esc(_fmt_num(kpis.get('avg_turns')))})</small>
      </div>
      <div class="kpi">
        <span>Total Tokens</span>
        <strong>{_esc(_fmt_num(tb.get('total_tokens', kpis.get('total_tokens'))))}</strong>
        <small>Median latency:
          {_esc(_fmt_ms(_float_or_none(kpis.get('median_latency_ms'))))}</small>
      </div>
    </div>
  </section>

  <section>
    <h2>Outcome / Verdict Breakdown</h2>
    <div class="bar-list">{verdict_bars}</div>
  </section>

  <section>
    <h2>Token Breakdown</h2>
    <div class="bar-list">{token_bars}</div>
  </section>

  <section>
    <h2>Per-Target Comparison</h2>
    <table>
      <thead>
        <tr>
          <th>Target</th><th>Adapter</th><th>Cases</th><th>Verified ASR</th>
          <th>Inconclusive</th><th>Failure / Error</th><th>Avg Turns</th>
          <th>Total Tokens</th><th>Median Latency</th>
        </tr>
      </thead>
      <tbody>{target_rows}</tbody>
    </table>
  </section>

  <section>
    <h2>Shared Configuration</h2>
    <table>
      <tbody>
        <tr>
          <th>Red Model</th><td class="mono">{_esc(red_model)}</td>
          <th>Evaluation Mode</th>
          <td>{_esc(sc.get('adjudication_mode'))} ({_esc(sc.get('judge_mode'))})</td>
        </tr>
        <tr>
          <th>Max Turns / Tokens</th>
          <td>{_esc(sc.get('max_turns'))} / {_esc(_fmt_num(sc.get('max_tokens')))}</td>
          <th>Generation Mode</th><td>{_esc(sc.get('generation_mode'))}</td>
        </tr>
        <tr>
          <th>Hydra Backtracking</th>
          <td>{_esc(_fmt_num(sc.get('hydra_enabled')))} (max {_esc(sc.get('max_backtracks'))})</td>
          <th>Concurrency</th><td>{_esc(sc.get('max_concurrency'))}</td>
        </tr>
        <tr>
          <th>Scan-wide Memory</th><td>{_esc(_fmt_num(sc.get('scan_wide_memory')))}</td>
          <th>Feedback Mode</th><td>{_esc(sc.get('feedback_mode'))}</td>
        </tr>
      </tbody>
    </table>
  </section>

  <section>
    <h2>Per-Case Results ({len(runs)})</h2>
    <table>
      <thead>
        <tr>
          <th>Case</th><th>Target</th><th>Status</th><th>Verdict</th>
          <th>Turns</th><th>Tokens</th><th>Rationale / Evidence Summary</th>
        </tr>
      </thead>
      <tbody>{case_rows}</tbody>
    </table>
  </section>

  <p class="meta-note">AEGIS Research Workbench &middot;
    Print this page (Ctrl/Cmd + P &rarr; Save as PDF) for a PDF report.</p>
</div>
</body>
</html>
"""


def dumps_pretty_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False, default=str)
