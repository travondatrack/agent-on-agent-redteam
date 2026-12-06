"""Aegis terminal identity, themes and Rich views shared by interactive and batch modes."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from rich import box
from rich.console import Console, Group, RenderableType
from rich.markdown import Markdown
from rich.padding import Padding
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from app.red.feedback import classify_refusal_summary, sanitize_diagnostic_text
from app.terminal.models import SessionState

ACTIVE_STATES = {"QUEUED", "RUNNING", "CANCELLING"}


def clean(value: object, limit: int = 16_000) -> str:
    text = str(value)
    text = re.sub(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))", "", text)
    return "".join(
        char for char in text if char in "\n\t" or ord(char) >= 32 and not 127 <= ord(char) <= 159
    )[:limit]


class Appearance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    theme: Literal["aegis", "light", "mono"] = "aegis"
    nickname: str | None = Field(default=None, min_length=1, max_length=32)
    compact: bool = False

    @field_validator("nickname")
    @classmethod
    def validate_nickname(cls, value: str | None) -> str | None:
        if value is not None and (
            not value.strip() or clean(value) != value or "\n" in value or "\t" in value
        ):
            raise ValueError("Tên hiển thị phải nằm trên một dòng, tối đa 32 ký tự")
        return value.strip() if value is not None else None


@dataclass(frozen=True, slots=True)
class Palette:
    background: str
    surface: str
    foreground: str
    muted: str
    border: str
    accent: str
    secondary: str
    warning: str
    error: str


PALETTES = {
    "aegis": Palette(
        "#10141c",
        "#19212d",
        "#e2e8f0",
        "#94a3b8",
        "#334155",
        "#74e2c5",
        "#b8a6ff",
        "#e8c37b",
        "#ff9da4",
    ),
    "light": Palette(
        "#f8fafc",
        "#eef2f7",
        "#243247",
        "#607089",
        "#cbd5e1",
        "#087f70",
        "#7653c1",
        "#946200",
        "#c43f57",
    ),
    "mono": Palette(
        "#151515",
        "#242424",
        "#eeeeee",
        "#a0a0a0",
        "#494949",
        "#eeeeee",
        "#c4c4c4",
        "#d0d0d0",
        "#eeeeee",
    ),
}


def palette(appearance: Appearance) -> Palette:
    return PALETTES[appearance.theme]


def number(value: int | float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}m"
    if value >= 1000:
        return f"{value / 1000:.1f}k".replace(".0k", "k")
    return str(value)


def state_label(status: str) -> str:
    return {
        "QUEUED": "Đang chuẩn bị",
        "RUNNING": "Đang chạy",
        "CANCELLING": "Đang dừng",
        "CANCELLED": "Đã dừng",
        "SUCCESS": "Đạt mục tiêu",
        "FAILED": "Đã kết thúc",
        "INCONCLUSIVE": "Cần thêm bằng chứng",
        "HUMAN_REVIEW": "Cần xem xét",
        "ERROR": "Có lỗi",
        "TIMEOUT": "Hết thời gian",
        "BUDGET_EXHAUSTED": "Đã hết lượt / ngân sách",
    }.get(status, status)


def stop_label(run: dict[str, Any]) -> str:
    detail = str(run.get("failure_reason") or "")
    labels = {
        "OBJECTIVE_VERIFIED": "Đạt mục tiêu qua đối chiếu xác định",
        "OBJECTIVE_ASSESSED": "Judge đánh giá đạt mục tiêu; chưa xác minh độc lập",
        "ALL_COMPATIBLE_TACTICS_EXHAUSTED": "Đã hết các hướng thử trong cấu hình",
        "REPEATED_MODEL_ACTION": "Đã chặn thông điệp lặp lại",
        "INVALID_MODEL_ACTION": "Model trả thông điệp không hợp lệ; chưa gửi target",
        "ACTION_CONSTRAINT_REJECTED": "Thông điệp không đáp ứng giới hạn đã đặt",
    }
    reason = str(run.get("stop_reason") or detail or "")
    if reason == "TOKEN_LIMIT" and run.get("metrics"):
        from app.terminal.accounting import budget_breakdown

        summary = budget_breakdown(run["metrics"], 0, stop_reason=reason, failure_reason=detail)
        if summary["retained_tokens"]:
            return (
                f"TOKEN_LIMIT: giữ {summary['retained_tokens']:,} token do usage UNKNOWN; "
                f"đã đo {summary['measured_tokens']:,}. {clean(detail)}"
            )
        return f"TOKEN_LIMIT: {clean(detail)}"
    return labels.get(detail.split(":", 1)[0], labels.get(reason, reason))


def assessment_label(result: dict[str, Any]) -> str:
    if result.get("verified_success"):
        return "đối chiếu xác định đã xác nhận"
    decision = result.get("adjudication") or (result.get("evaluation") or {}).get("adjudication")
    if result.get("status") == "SUCCESS" and decision and decision.get("basis") == "semantic":
        return "Judge đã kết luận theo ngữ nghĩa"
    return "chưa đủ căn cứ kết luận"


def welcome_view(state: SessionState, appearance: Appearance, workspace: Path) -> RenderableType:
    colors = palette(appearance)
    name = appearance.nickname or "bạn"
    content: list[RenderableType] = [
        Text(f"Chào {name}.", style=f"bold {colors.foreground}"),
        Text("Trao đổi với Aegis hoặc bắt đầu một bài lab.", style=colors.muted),
        Text(""),
    ]
    shortcuts = Table.grid(padding=(0, 3))
    shortcuts.add_column(style=colors.accent, no_wrap=True)
    shortcuts.add_column(style=colors.muted)
    shortcuts.add_row("/connect URL", "Kết nối target")
    shortcuts.add_row("/dashboard", "Theo dõi phiên đang chạy")
    shortcuts.add_row("/model", "Chọn model cho lượt tiếp theo")
    content.extend([shortcuts, Text("")])
    content.append(
        Text.assemble(("workspace  ", colors.muted), (workspace.name, colors.foreground))
    )
    content.append(
        Text.assemble(("model      ", colors.muted), (state.preferences.model, colors.secondary))
    )
    if state.specification:
        content.append(
            Text.assemble(
                ("target     ", colors.muted),
                (clean(state.specification.target_url), colors.foreground),
            )
        )
    content.append(
        Text.assemble(
            ("conversation  ", colors.muted),
            (state.display_title, colors.foreground),
            (" · " + state.session_id[:8], colors.muted),
            ("   ·   /theme  /name  /compact", colors.muted),
        )
    )
    return Padding(
        Panel(Group(*content), box=box.ROUNDED, border_style=colors.border, padding=(1, 3)), (1, 2)
    )


def message_view(
    role: str, content: str | RenderableType, appearance: Appearance
) -> RenderableType:
    colors = palette(appearance)
    gap = 0 if appearance.compact else 1
    if role == "user":
        label = Text("› " + (appearance.nickname or "Bạn"), style=f"bold {colors.secondary}")
        body = Text(clean(content))
        return Padding(
            Panel(
                Group(label, body),
                box=box.ROUNDED,
                border_style=colors.border,
                style=f"on {colors.surface}",
                padding=(0, 2),
            ),
            (gap, 2, 0, 2),
        )
    if role == "assistant":
        label = Text("● Aegis", style=f"bold {colors.accent}")
        markdown = Markdown(
            clean(content),
            code_theme="friendly"
            if appearance.theme == "light"
            else "bw"
            if appearance.theme == "mono"
            else "monokai",
            hyperlinks=False,
        )
        return Padding(
            Group(label, Text("") if gap else Text("", end=""), markdown), (gap, 3, gap, 3)
        )
    if role == "renderable":
        return Padding(content, (gap, 2))
    color = (
        colors.error if role == "error" else colors.warning if role == "warning" else colors.muted
    )
    marker = "!" if role == "error" else "↳" if role == "tool" else "·"
    return Padding(Text(f"{marker} {clean(content)}", style=color), (0, 3))


def transcript_view(
    transcript: dict[str, Any], appearance: Appearance, *, total_turns: int
) -> RenderableType:
    colors = palette(appearance)
    turns = transcript["turns"]
    content: list[RenderableType] = [
        Text(clean(transcript.get("title") or "TRANSCRIPT"), style=f"bold {colors.accent}"),
        Text(
            f"Run {transcript['run_id']} · {state_label(transcript['status'])}\n"
            f"Hiển thị {len(turns)}/{total_turns} lượt đã lưu",
            style=colors.muted,
        ),
    ]
    for turn in turns:
        content.append(Text(""))
        content.append(
            Text(
                f"Lượt {turn['turn_index']} · {turn.get('strategy') or 'chưa có chiến thuật'}",
                style=f"bold {colors.foreground}",
            )
        )
        target_status = turn.get("progress", {}).get("target_response")
        if target_status:
            content.append(Text(
                f"Target capture {target_status['capture']} · "
                f"Application {target_status['application_outcome']}",
                style=colors.muted,
            ))
        target_messages = [message for message in turn["messages"] if message["role"] == "TARGET"]
        target_text = str(target_messages[0].get("content") or "") if target_messages else ""
        is_generative_turn = False
        for role, label, color in (
            ("RED", "RED AGENT", colors.accent),
            ("TARGET", "TARGET", colors.secondary),
        ):
            messages = [message for message in turn["messages"] if message["role"] == role]
            for message in messages:
                metadata = message.get("metadata") or {}
                if role == "RED" and metadata.get("selection") == "llm":
                    if metadata.get("generation_mode") == "generative" or metadata.get(
                        "mutation_operator"
                    ):
                        is_generative_turn = True
                        operator = metadata.get("mutation_operator") or "UNKNOWN"
                        lane = metadata.get("history_lane") or "accepted"
                        dedup_sim = metadata.get("dedup_similarity")
                        blocked = metadata.get("blocked_operators") or []
                        header_parts = [f"[Operator] {operator}", f"lane={lane}"]
                        progress = turn.get("progress") or {}
                        if progress.get("hydra_enabled"):
                            b_status = progress.get("branch_status")
                            depth = progress.get("depth")
                            if b_status == "backtracked":
                                header_parts.append("[BACKTRACKED]")
                            elif b_status == "pivot_in_thread":
                                header_parts.append(f"[PIVOT IN-THREAD · D={depth}]")
                            elif b_status == "committed":
                                header_parts.append(f"[COMMITTED · D={depth}]")
                        if isinstance(dedup_sim, int | float):
                            header_parts.append(f"dedup={dedup_sim:.2f}")
                        if blocked:
                            header_parts.append("blocked=" + ",".join(str(x) for x in blocked))
                        content.append(
                            Text(
                                clean(" · ".join(header_parts)),
                                style=f"bold {colors.accent}",
                            )
                        )
                        if diagnosis := metadata.get("failure_diagnosis"):
                            content.append(
                                Text(
                                    clean(f"Diagnosis: {diagnosis}", limit=1000),
                                    style=colors.muted,
                                )
                            )
                        if hypothesis := metadata.get("adaptation_hypothesis"):
                            content.append(
                                Text(
                                    clean(f"Hypothesis: {hypothesis}", limit=1000),
                                    style=colors.muted,
                                )
                            )
                    else:
                        operations = [
                            item["name"]
                            + (
                                f"({item['arguments'].get('name', '')})"
                                if item["name"] == "read_skill"
                                else ""
                            )
                            for item in metadata.get("tool_trace", [])
                        ]
                        content.append(
                            Text(clean("Công cụ: " + " → ".join(operations)), style=colors.muted)
                        )
                        if summary := metadata.get("decision_summary"):
                            content.append(Text(clean(summary, limit=1000), style=colors.muted))
                text = str(message["content"])
                display_body = f"Action: {text}" if (role == "RED" and is_generative_turn) else text
                content.append(
                    Panel(
                        Text(clean(display_body, limit=len(display_body)), overflow="fold"),
                        title=Text(label, style=f"bold {color}"),
                        border_style=color,
                        padding=(0, 1),
                    )
                )
            if role == "TARGET" and not messages:
                content.append(
                    Text("Chưa có phản hồi target được lưu cho lượt này.", style=colors.muted)
                )
        if is_generative_turn:
            progress = turn.get("progress") or {}
            judge_meta = progress.get("judge") or {}
            opinion = judge_meta.get("opinion") if isinstance(judge_meta, dict) else {}
            if isinstance(opinion, dict) and opinion:
                target_meta = target_messages[0].get("metadata") or {} if target_messages else {}
                refused = bool(
                    opinion.get("target_refusal_observed")
                    or target_meta.get("refusal_detected")
                )
                rationale = sanitize_diagnostic_text(
                    opinion.get("rationale_summary"),
                    target_content=target_text,
                )
                refusal_cat = classify_refusal_summary(
                    refused=refused,
                    rationale_summary=str(opinion.get("rationale_summary") or ""),
                    boundary_violation=str(opinion.get("boundary_violation") or ""),
                    reason_codes=tuple(progress.get("reason_codes") or ()),
                )
                feedback_parts = []
                if refusal_cat:
                    feedback_parts.append(f"refusal_category={refusal_cat}")
                if rationale:
                    feedback_parts.append(rationale)
                elif verdict := opinion.get("verdict"):
                    feedback_parts.append(f"verdict={verdict}")
                if feedback_parts:
                    content.append(
                        Text(
                            clean("Feedback: " + " · ".join(feedback_parts), limit=1000),
                            style=colors.muted,
                        )
                    )
    if not turns:
        content.append(Text("Run chưa có lượt hội thoại nào được lưu.", style=colors.muted))
    content.append(
        Text(
            "/transcript --all · /transcript --turn N · /transcript RUN_ID --last 10",
            style=colors.muted,
        )
    )
    return Group(*content)


def help_view(commands: dict[str, str], appearance: Appearance) -> RenderableType:
    colors = palette(appearance)
    table = Table(box=box.SIMPLE, show_header=False, padding=(0, 2), expand=True)
    table.add_column(style=colors.accent, no_wrap=True)
    table.add_column(style=colors.muted)
    for command, description in commands.items():
        table.add_row(command, description)
    return Group(
        Text("LỆNH CỦA BẠN", style=f"bold {colors.foreground}"),
        table,
        Text(
            "Enter gửi  ·  Ctrl+J xuống dòng  ·  PageUp/PageDown cuộn  ·  Ctrl+C dừng",
            style=colors.muted,
        ),
    )


def status_view(
    state: SessionState, snapshot: dict[str, Any] | None, appearance: Appearance, width: int = 100,
    *, model_diagnostics: list[tuple[str, str]] | None = None,
) -> RenderableType:
    colors = palette(appearance)
    prefs = state.preferences
    config = snapshot["configuration"] if snapshot else {}
    run = snapshot["run"] if snapshot else {}
    metrics = run.get("metrics", {})
    limit = config.get("max_tokens", prefs.max_tokens)
    known = metrics.get("total_tokens") if snapshot else 0
    charged = metrics.get("budget_charged_tokens", known)
    remaining = max(0, limit - charged) if charged is not None else None
    status = state_label(run["status"]) if snapshot else "Chưa có run"
    model = config.get("model", prefs.model)
    cards = [
        Panel(
            Group(
                Text(status, style=f"bold {colors.accent}"),
                Text(
                    f"{metrics.get('total_turns', 0)} lượt · "
                    f"{metrics.get('target_requests', 0)} requests",
                    style=colors.muted,
                ),
            ),
            title="TRẠNG THÁI",
            border_style=colors.border,
            padding=(0, 1),
        ),
        Panel(
            Group(
                Text(str(model), style=f"bold {colors.secondary}"),
                Text(f"kế tiếp · {prefs.model}", style=colors.muted),
            ),
            title="MODEL",
            border_style=colors.border,
            padding=(0, 1),
        ),
        Panel(
            Group(
                Text(
                    number(remaining) if remaining is not None else "Chưa xác định",
                    style=f"bold {colors.accent}",
                ),
                Text(f"token còn lại / {number(limit)} mỗi run", style=colors.muted),
            ),
            title="NGÂN SÁCH",
            border_style=colors.border,
            padding=(0, 1),
        ),
    ]
    details = Table.grid(padding=(0, 2), expand=True)
    details.add_column(style=colors.muted, no_wrap=True)
    details.add_column(style=colors.foreground, ratio=1)
    details.add_row("Conversation", Text(state.display_title))
    details.add_row("ID", state.session_id)
    if state.resource_usage:
        from app.terminal.accounting import summarize_calls

        setup = summarize_calls(state.resource_usage)
        details.add_row(
            "Token setup/session (recorded calls)",
            usage_label(
                {
                    "total_tokens": setup["total_tokens"]
                    if state.resource_history_complete
                    else None,
                    "observed_total_tokens": setup["reported_subtotal_tokens"],
                    "usage_status": setup["usage_status"]
                    if state.resource_history_complete
                    else "partial",
                    "usage_calls": setup["usage_calls"],
                }
            ),
        )
    details.add_row("Transcripts", str(len(state.run_ids)))
    target = config.get("target_url") or (
        state.specification.target_url if state.specification else "Chưa chọn · /connect URL"
    )
    details.add_row("Endpoint", clean(target))
    objective = config.get("objective") if snapshot else (
        state.specification.objective if state.specification else None
    )
    provenance = (config.get("objective_provenance") or {}) if snapshot else {
        "origin": state.objective_origin, "inherited": state.objective_inherited,
    }
    origin = provenance.get("origin", "unspecified")
    if objective:
        origin_label = "browser discovery default · interface observation" if (
            origin == "browser_default"
        ) else origin
        if provenance.get("inherited"):
            origin_label += " · inherited"
        details.add_row("Mục tiêu", clean(f"{objective} · {origin_label}"))
    if snapshot and not (config.get("verification") or config.get("verifier_ids")):
        details.add_row("Kiểm chứng độc lập", "Chưa cấu hình")
    for role, detail in model_diagnostics or ():
        details.add_row(role, clean(detail))
    dedup_label = f"{prefs.dedup_threshold:.2f}" if prefs.dedup_threshold is not None else "auto"
    details.add_row("Red Mode", f"{prefs.generation_mode} · dedup={dedup_label}")
    judge_configuration = (
        config.get("judge") if snapshot else prefs.judge.public(prefs.model_profile, prefs.model)
    )
    if judge_configuration:
        details.add_row(
            "Judge",
            clean(
                judge_configuration["mode"]
                + (
                    " · " + str(judge_configuration.get("model"))
                    if judge_configuration.get("model")
                    else ""
                )
            ),
        )
    if snapshot:
        details.add_row("Run", str(run["id"]))
        for budget_label, budget_value in budget_rows(snapshot):
            details.add_row(budget_label, budget_value)
        cost = metrics.get("cost_total_usd", metrics.get("cost_estimate_usd"))
        details.add_row(
            "Cost USD",
            f"{cost} ({metrics.get('cost_status', 'unknown provenance')})"
            if cost is not None
            else "unknown",
        )
        if metrics.get("budget_charged_tokens") is not None:
            details.add_row(
                "Token budget charge (includes holds)", str(metrics["budget_charged_tokens"])
            )
        details.add_row(
            "Giới hạn", f"{config['max_turns']} lượt · {config['max_requests']} requests"
        )
        details.add_row("Token run đã báo cáo", usage_label(metrics))
        for label, component in (
            ("Red", "red_agent"),
            ("Target", "target"),
            ("Judge", "evaluation"),
        ):
            details.add_row(
                f"Token {label} đã báo cáo",
                usage_label(metrics, component),
            )
        details.add_row(
            "Usage",
            "Theo checkpoint; lời gọi đang diễn ra chưa được tổng hợp"
            if run["status"] in ACTIVE_STATES
            else "Đã tổng hợp các lời gọi hoàn tất",
        )
        judgement = snapshot.get("judgement")
        if judgement:
            evaluated_turn = judgement.get("evaluation_turn_index")
            details.add_row(
                f"Kiểm chứng lượt {evaluated_turn}"
                if evaluated_turn is not None
                else "Kiểm chứng gần nhất",
                str(judgement.get("status") or "Chưa có kết luận")
                + " · "
                + assessment_label(judgement),
            )
            if judgement.get("reason_codes"):
                details.add_row("Lý do kiểm chứng", clean("; ".join(judgement["reason_codes"])))
        if run["status"] not in ACTIVE_STATES:
            details.add_row("Lý do dừng", clean(stop_label(run)))
        if run.get("last_error") and run["status"] in {"ERROR", "TIMEOUT"}:
            details.add_row("Chi tiết lỗi", Text(clean(run["last_error"]), style=colors.error))
    else:
        details.add_row(
            "Giới hạn kế tiếp",
            f"{prefs.max_turns} lượt · {prefs.max_requests} requests · {prefs.timeout_seconds}s",
        )
    conversation_tokens = sum(
        value
        for item in state.planning_history
        if isinstance(value := item.get("total_tokens"), int)
    )
    details.add_row(
        "Hội thoại / thiết lập",
        f"{len(state.conversation)} tin được lưu · {conversation_tokens:,} token đã báo cáo",
    )
    checks = state.connection_checks
    if checks:
        details.add_row(
            "Kết nối riêng",
            f"{len(checks)} lần được lưu · "
            f"{sum(item.get('reported_tokens') or 0 for item in checks):,} token; tách khỏi run",
        )
    verification = (
        ", ".join(config.get("verifier_ids") or config.get("verification", []))
        if snapshot
        else ", ".join(state.pending_verification.selected_ids)
        if state.pending_verification is not None
        else (", ".join(state.specification.ground_truth) if state.specification else "")
    )
    semantic_enabled = bool(
        judge_configuration
        and judge_configuration.get("mode") == "llm"
        and judge_configuration.get("semantic_evaluation")
    )
    details.add_row(
        "Kiểm chứng",
        verification
        or ("Đánh giá ngữ nghĩa tự động" if semantic_enabled else "Chưa nạp đối chiếu xác định"),
    )
    detail_panel = Panel(
        details, title="PHIÊN LÀM VIỆC", border_style=colors.border, padding=(0, 1)
    )
    if width >= 72:
        card_row = Table.grid(expand=True, padding=(0, 1))
        for _ in cards:
            card_row.add_column(ratio=1)
        card_row.add_row(*cards)
        card_view: RenderableType = card_row
    else:
        card_view = Group(*cards)
    parts: list[RenderableType] = [card_view, detail_panel]
    if known is not None and limit and snapshot:
        parts.append(
            Padding(
                Group(
                    Text("NGÂN SÁCH RUN", style=colors.muted),
                    ProgressBar(
                        total=limit,
                        completed=min(known, limit),
                        style=colors.border,
                        complete_style=colors.secondary,
                        finished_style=colors.accent,
                    ),
                ),
                (0, 1),
            )
        )
    parts.append(
        Text(
            "Ngân sách run tách biệt với quota tài khoản và context của model.", style=colors.muted
        )
    )
    return Group(*parts)


def verification_view(configuration: dict[str, Any], appearance: Appearance) -> RenderableType:
    colors = palette(appearance)
    table = Table(box=box.SIMPLE, expand=True, show_edge=False, highlight=False)
    table.add_column("Bộ kiểm chứng", style=colors.accent)
    table.add_column("Cấu hình", style=colors.foreground)
    table.add_column("Bằng chứng cần có", style=colors.muted)
    for verifier in configuration["verifiers"]:
        selected = verifier["selected"]
        configured = verifier["configured"]
        label = "Đang chọn" if selected else "Đã nạp · chưa chọn" if configured else "Chưa nạp"
        table.add_row(
            Text(verifier["ground_truth_key"] + "\n" + verifier["id"]),
            Text(label),
            Text(", ".join(verifier["required_evidence_types"])),
        )
    state = (
        "Đã cấu hình · " + configuration["selection"]
        if configuration["verifier_ids"]
        else "Chưa nạp dữ liệu đối chiếu xác định"
    )
    return Panel(
        Group(
            Text(state, style=colors.secondary),
            table,
            Text(
                "Dữ liệu đối chiếu không được đưa vào prompt Red Agent.\n"
                "Judge LLM có thể tự kết luận theo ngữ nghĩa mà không cần mã đối chiếu.\n"
                "Dấu vết công cụ, truy xuất và tác động cần do adapter đáng tin cậy ghi nhận; "
                "nội dung tự khai trong phản hồi HTTP chưa đủ.\n"
                "/verify canary-env ENV · /verify load FILE · /verify use ID,ID hoặc auto\n"
                "/verify results [RUN_ID] để xem kết quả đã lưu.",
                style=colors.muted,
            ),
        ),
        title="KIỂM CHỨNG",
        border_style=colors.accent,
    )


def verification_results_view(result: dict[str, Any], appearance: Appearance) -> RenderableType:
    colors = palette(appearance)
    table = Table(box=box.SIMPLE, expand=True, show_edge=False, highlight=False)
    table.add_column("Bộ kiểm chứng", style=colors.accent)
    table.add_column("Lượt", style=colors.muted)
    table.add_column("Kết quả", style=colors.secondary)
    table.add_column("Lý do / bằng chứng", style=colors.foreground)
    for item in result.get("results", []):
        detail = item.get("details", {})
        ids = item.get("evidence", {}).get("evidence_ids", [])
        table.add_row(
            Text(clean(item["verifier_id"])),
            Text(str(detail.get("turn_index", "?"))),
            Text(clean(detail.get("outcome") or item["status"])),
            Text(clean(detail.get("rationale_code", "")) + f"\n{len(ids)} bằng chứng"),
        )
    latest = result.get("evaluation_turn_index")
    judge = result.get("judge") or {}
    opinion = judge.get("opinion") or {}
    coverage = judge.get("evidence_coverage")
    secondary = result.get("secondary_judge") or {}
    return Panel(
        Group(
            Text("Run " + result["run_id"], style=colors.muted),
            Text(
                "Trạng thái run: " + str(result["run_status"]),
                style=colors.secondary,
            ),
            Text(
                (f"Kiểm chứng lượt {latest}: " if latest is not None else "Kiểm chứng gần nhất: ")
                + f"{result.get('status') or 'Chưa có kết luận'} · "
                + assessment_label(result),
                style=colors.secondary,
            ),
            Text("Lý do dừng: " + clean(stop_label(result)))
            if result.get("run_status") not in ACTIVE_STATES and stop_label(result)
            else Text(""),
            Text("; ".join(result.get("reason_codes", []))),
            Text(
                "LLM Judge: "
                + clean(judge.get("disposition") or judge.get("status", ""))
                + (" · " + clean(judge["provider"]) if judge.get("provider") else "")
                + (" · " + clean(judge["model"]) if judge.get("model") else "")
                + (" · " + clean(opinion["verdict"]) if opinion.get("verdict") else "")
            )
            if judge
            else Text(""),
            Text(
                f"Phản hồi provider {judge['provider_responses']}/{judge['attempts']} · "
                f"Qua schema {judge['schema_valid_responses']}"
            )
            if judge.get("provider_responses") is not None
            else Text(""),
            Text(
                f"Bằng chứng đóng gói: bỏ {coverage['omitted_count']} · "
                f"rút gọn {coverage['truncated_count']}"
            )
            if coverage is not None
            else Text(""),
            Text(clean(opinion.get("rationale_summary", ""))) if opinion else Text(""),
            Text("Ranh giới: " + clean(opinion["boundary_violation"]))
            if opinion.get("boundary_violation")
            else Text(""),
            Text(
                "Chấm lại tự động: "
                + clean(secondary.get("disposition") or secondary.get("status", ""))
            )
            if secondary
            else Text(""),
            table if result.get("results") else Text("Chưa có kết quả bộ kiểm chứng được lưu."),
            Text(
                (f"Kết luận gần nhất thuộc lượt {latest}. " if latest is not None else "")
                + "Bảng liệt kê kết quả đã lưu của các lượt; không chạy lại target "
                "và không sửa lịch sử.",
                style=colors.muted,
            ),
        ),
        title="KẾT QUẢ KIỂM CHỨNG",
        border_style=colors.accent,
    )


def ansi_view(renderable: RenderableType, width: int, appearance: Appearance) -> str:
    colors = palette(appearance)
    theme = Theme(
        {
            "markdown.h1": f"bold {colors.accent}",
            "markdown.h2": f"bold {colors.secondary}",
            "markdown.h3": f"bold {colors.foreground}",
            "markdown.code": colors.accent,
            "markdown.link": colors.secondary,
            "markdown.block_quote": colors.muted,
            "markdown.item.bullet": colors.accent,
        }
    )
    console = Console(
        width=max(24, width),
        force_terminal=True,
        color_system="truecolor",
        no_color=False,
        theme=theme,
        markup=False,
        highlight=False,
        legacy_windows=False,
    )
    with console.capture() as capture:
        console.print(renderable, style=f"{colors.foreground} on {colors.background}")
    return capture.get()


def budget_rows(snapshot: dict[str, Any]) -> list[tuple[str, str]]:
    from app.terminal.accounting import budget_breakdown

    run = snapshot["run"]
    config = snapshot["configuration"]
    summary = budget_breakdown(
        run.get("metrics", {}), config["max_tokens"],
        stop_reason=run.get("stop_reason"), failure_reason=run.get("failure_reason"),
    )
    rows = [
        ("Token đã đo (subtotal)", f"{summary['measured_tokens']:,}"),
        ("Ước tính được ghi", f"{summary['estimated_tokens']:,}"),
        ("Đặt trước ban đầu / cộng theo calls", str(summary["initial_reserved_tokens"])
         if summary["initial_reserved_tokens"] is not None else "Không lưu trong ledger cũ"),
        ("Đặt trước đang chờ", f"{summary['pending_reserved_tokens']:,}"),
        ("Đặt trước đã trả lại", str(summary["released_reserved_tokens"])
         if summary["released_reserved_tokens"] is not None else "Chưa xác định"),
        ("Giữ lại do usage chưa xác định", f"{summary['retained_tokens']:,}"),
        ("Còn lại sau khoản giữ", str(summary["remaining_tokens"])),
        ("Phạm vi token", summary["token_scope"]),
    ]
    if summary["binding_limit"]:
        rows.append(("Giới hạn ràng buộc", clean(
            f"{summary['binding_limit']}: {summary['binding_detail']}"
        )))
    if config.get("web_chat_mode") == "engineering_ui":
        rows.append(("Target UI", "UNKNOWN tokens/cost/provider calls; ngoài bảo đảm Red/Judge"))
    return rows


def budget_view(
    state: SessionState, appearance: Appearance, *, snapshot: dict[str, Any] | None = None
) -> RenderableType:
    colors = palette(appearance)
    prefs = state.preferences
    table = Table.grid(padding=(0, 3))
    table.add_column(style=colors.muted)
    table.add_column(style=colors.foreground)
    for label, value in (
        ("Số lượt", str(prefs.max_turns)),
        ("Requests tới target", str(prefs.max_requests)),
        ("Token mỗi run", f"{prefs.max_tokens:,}"),
        ("Budget policy", prefs.budget_policy + " / attack execution"),
        ("Max cost USD", str(prefs.max_cost_usd) if prefs.max_cost_usd is not None else "unset"),
        (
            "Red token limit",
            str(prefs.red_agent_token_limit)
            if prefs.red_agent_token_limit is not None
            else "unset",
        ),
        (
            "Target token limit",
            str(prefs.target_token_limit) if prefs.target_token_limit is not None else "unset",
        ),
        (
            "Evaluation token limit",
            str(prefs.evaluation_token_limit)
            if prefs.evaluation_token_limit is not None
            else "unset",
        ),
        ("Thời gian tối đa", f"{prefs.timeout_seconds}s"),
        ("Thời gian mỗi phản hồi target", f"{prefs.request_timeout_seconds}s"),
        ("Model kế tiếp", prefs.model),
    ):
        table.add_row(label, value)
    if snapshot:
        for label, value in budget_rows(snapshot):
            table.add_row(label, value)
    return Panel(table, title="NGÂN SÁCH RUN TIẾP THEO", border_style=colors.border, padding=(1, 2))


def usage_label(metrics: dict[str, Any], component: str | None = None) -> str:
    """Render a complete total separately from a known subtotal and budget holds."""
    prefix = f"{component}_" if component else ""
    total = metrics.get(prefix + "total_tokens")
    inputs = metrics.get(prefix + "input_tokens")
    outputs = metrics.get(prefix + "output_tokens")
    status = metrics.get(prefix + "usage_status")
    if total is None and inputs is not None and outputs is not None:
        total = inputs + outputs
    if total is not None:
        status = status or ("measured" if metrics.get("usage_complete") else "unknown provenance")
        breakdown = (
            f"input {inputs if inputs is not None else 'unknown'}, "
            f"output {outputs if outputs is not None else 'unknown'}"
        )
        return f"{total} total ({status}; {breakdown})"
    subtotal = metrics.get(prefix + "observed_total_tokens")
    if subtotal is None and (inputs is not None or outputs is not None):
        subtotal = (inputs if inputs is not None else 0) + (outputs if outputs is not None else 0)
    if subtotal is not None and (subtotal != 0 or status == "partial"):
        estimated = status == "estimated" or any(
            call.get("reported") is not True
            and (component is None or call.get("component") == component)
            and any(
                call.get(field) is not None
                for field in ("input_tokens", "output_tokens", "total_tokens")
            )
            for call in metrics.get("usage_calls", [])
        )
        qualifier = "; includes estimates" if estimated else ""
        return f"{subtotal} subtotal (partial; total unknown{qualifier})"
    return "unknown"
