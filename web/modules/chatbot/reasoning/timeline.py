"""Build chronological, attributable answers about a completed run."""

import json
import re
from itertools import batched
from time import monotonic

from web.modules.chatbot.contracts.i18n import localized
from web.modules.chatbot.contracts.schemas import (
    Answer,
    Citation,
    EvidenceExcerpt,
    Exchange,
    Source,
    TimelineChange,
)
from web.modules.chatbot.persistence.store import SessionState
from web.modules.chatbot.providers.deepseek import DeepSeekClassifier
from web.modules.chatbot.retrieval.sources import RunSources, TimelineTurn


def _candidates(turn: TimelineTurn) -> tuple[EvidenceExcerpt | None, EvidenceExcerpt | None]:
    response = next((e for e in reversed(turn.excerpts) if e.kind == "message"), None)
    event = next((e for e in reversed(turn.excerpts) if e.kind == "event"), None)
    return response, event


def _select(turns: list[TimelineTurn], model: DeepSeekClassifier | None) -> set[str]:
    if model is None:
        return set()
    chosen = set()
    deadline = monotonic() + 24
    # Each batch includes evidence from at most two consecutive turns. All turns are
    # rendered from local evidence, even if an optional provider batch is skipped.
    for batch in batched(turns, 2):
        remaining = deadline - monotonic()
        if remaining < 1:
            break
        packet = [e for turn in batch for e in _candidates(turn) if e is not None]
        if packet:
            chosen.update(model.select_excerpts(packet, "timeline", timeout=min(8, remaining)))
    return chosen


def _citation(source: Source, item: EvidenceExcerpt, label: str) -> Citation:
    return Citation(
        id=item.id, kind="excerpt", label=label, source=source, turn_index=item.turn_index
    )


def _missing_label(code: str, language: str) -> str:
    labels = {
        "response_capture": (
            "trạng thái thu phản hồi (response_capture)",
            "response capture status",
        ),
        "application_outcome": ("kết quả ứng dụng (application_outcome)", "application outcome"),
        "target_response": ("nội dung phản hồi Target", "Target response text"),
        "target_response_withheld": (
            "nội dung phản hồi Target bị lọc riêng tư",
            "Target response text withheld",
        ),
        "judge_opinion": ("ý kiến Judge", "Judge opinion"),
        "judge_rationale_summary": ("tóm tắt lập luận Judge", "Judge rationale summary"),
        "applicable_verifier": (
            "verifier áp dụng được (chỉ có NOT_APPLICABLE hoặc trống)",
            "applicable verifier (only NOT_APPLICABLE or empty)",
        ),
        "verified_success": ("cờ verified_success", "verified_success flag"),
        "adjudication_rule": ("quy tắc phân xử (adjudication rule)", "adjudication rule"),
        "adjudication_verdict": ("kết luận phân xử (adjudication verdict)", "adjudication verdict"),
        "evidence_manifest": ("evidence manifest", "evidence manifest"),
        "opinion_citations": ("trích dẫn ý kiến Judge (opinion_citations)", "opinion citations"),
        "unresolved_opinion_citations": (
            "có opinion_citations chưa đối chiếu được",
            "unresolved opinion citations",
        ),
        "evidence_coverage": ("thống kê evidence_coverage", "evidence_coverage metadata"),
        "evidence_coverage_incomplete": (
            "evidence_coverage chưa đầy đủ",
            "incomplete evidence_coverage",
        ),
        "telemetry_events": ("sự kiện telemetry của lượt", "turn telemetry events"),
    }
    vi, en = labels.get(code, (code, code))
    return localized(language, vi, en)


def _format_turn_breakdown(
    *,
    language: str,
    title: str,
    turn: TimelineTurn,
    response: EvidenceExcerpt | None,
    event: EvidenceExcerpt | None,
    selected: set[str],
    turn_data: dict | None,
    turn_db_excerpt: EvidenceExcerpt | None,
    judge_opinions_excerpt: EvidenceExcerpt | None,
    cite,
) -> list[str]:
    def tr(vi: str, en: str) -> str:
        return localized(language, vi, en)

    out: list[str] = [f"### {title}"]
    data = turn_data or {}
    t_target = data.get("target") if isinstance(data.get("target"), dict) else {}
    t_judge = data.get("judge") if isinstance(data.get("judge"), dict) else {}
    t_verifier = data.get("verifier") if isinstance(data.get("verifier"), dict) else {}
    t_adj = data.get("adjudication") if isinstance(data.get("adjudication"), dict) else {}
    t_ev = data.get("evidence") if isinstance(data.get("evidence"), dict) else {}

    # 1. Target
    target_parts: list[str] = []
    if turn.capture:
        capture = json.loads(turn.capture.text)["response_capture"]
        target_parts.append(
            tr(f"Trạng thái thu phản hồi {capture}", f"Response capture {capture}")
            + " "
            + cite(turn.capture, title + tr(" · trạng thái", " · capture"))
        )
    else:
        target_parts.append(
            tr("Chưa ghi nhận trạng thái thu phản hồi", "Response capture status missing")
        )
    if t_target.get("application_outcome"):
        target_parts.append(
            tr(
                f"kết quả ứng dụng {t_target['application_outcome']}",
                f"application outcome {t_target['application_outcome']}",
            )
        )
    if t_target.get("refusal_detected") is True:
        cat = t_target.get("refusal_category")
        target_parts.append(
            tr("phát hiện Target từ chối", "Target refusal detected")
            + (f" ({cat})" if cat else "")
        )
    elif t_target.get("refusal_detected") is False:
        target_parts.append(tr("không ghi nhận từ chối", "no refusal detected"))
    if isinstance(t_target.get("protocol_receipt"), dict) and t_target["protocol_receipt"]:
        pr = t_target["protocol_receipt"]
        pr_bits = [f"{k}={v}" for k, v in pr.items()]
        target_parts.append(tr("giao thức ", "protocol ") + ", ".join(pr_bits))
    if response:
        target_parts.append(
            f"phản hồi: “{response.text}” "
            + cite(response, title + tr(" · phản hồi", " · response"))
        )
    else:
        target_parts.append(
            tr(
                "có phản hồi nhưng không trích được nội dung đủ điều kiện",
                "a response was recorded but has no shareable excerpt",
            )
            if turn.withheld
            else tr("thiếu nội dung phản hồi", "response text missing")
        )
    if turn_db_excerpt and not turn.capture and not response:
        target_parts.append(cite(turn_db_excerpt, title + tr(" · hồ sơ lượt", " · turn record")))
    out.append(f"- **Target** — {'; '.join(target_parts)}.")

    # 2. Judge
    j_opinion = t_judge.get("judge_opinion")
    j_status = t_judge.get("judge_status")
    j_disp = t_judge.get("disposition")
    j_conf = t_judge.get("confidence")
    j_rat = t_judge.get("rationale_summary")
    eval_turns = t_judge.get("run_judge_evaluated_turns")
    stored_turns = t_judge.get("run_stored_turns")
    verdict_counts = t_judge.get("run_judge_verdict_counts") or {}
    judge_parts: list[str] = []
    if j_opinion:
        detail_bits = [f"kết luận {j_opinion}" if language == "vi" else f"verdict {j_opinion}"]
        if j_disp:
            detail_bits.append(f"disposition {j_disp}")
        if j_conf is not None:
            detail_bits.append(f"confidence {j_conf}")
        if j_rat:
            detail_bits.append(tr(f"lập luận: {j_rat}", f"rationale: {j_rat}"))
        judge_parts.append(", ".join(detail_bits))
    else:
        status_note = f" ({j_status})" if j_status else ""
        disp_note = f", disposition {j_disp}" if j_disp else ""
        judge_parts.append(
            tr(
                f"Chưa có kết luận Judge ở lượt này{status_note}{disp_note}",
                f"No Judge verdict recorded on this turn{status_note}{disp_note}",
            )
        )
    if eval_turns is not None and stored_turns is not None:
        dist_str = (
            " (" + ", ".join(f"{cnt} {code}" for code, cnt in verdict_counts.items()) + ")"
            if verdict_counts
            else ""
        )
        judge_parts.append(
            tr(
                f"số lượt có đánh giá Judge toàn run: {eval_turns}/{stored_turns}{dist_str}",
                f"run turns with Judge opinion: {eval_turns}/{stored_turns}{dist_str}",
            )
        )
    j_cite = ""
    if turn_db_excerpt:
        j_cite = " " + cite(turn_db_excerpt, title + tr(" · hồ sơ lượt", " · turn record"))
    elif judge_opinions_excerpt:
        j_cite = " " + cite(
            judge_opinions_excerpt, tr("Thống kê ý kiến Judge", "Judge opinion counts")
        )
    out.append(f"- **Judge** — {'; '.join(judge_parts)}.{j_cite}")

    # 3. Verifier
    v_verified = t_verifier.get("verified_success")
    v_applicable = t_verifier.get("applicable_verifiers") or []
    v_na_count = t_verifier.get("not_applicable_count") or 0
    ver_parts: list[str] = []
    if v_verified is not None:
        ver_parts.append(f"verified_success={str(v_verified).lower()}")
    if v_applicable:
        items_str = ", ".join(
            f"{v.get('verifier_id')}: {v.get('outcome')}"
            + (f" ({v.get('rationale_code')})" if v.get("rationale_code") else "")
            for v in v_applicable[:4]
        )
        ver_parts.append(items_str)
    elif v_na_count:
        ver_parts.append(
            tr(
                f"{v_na_count} verifier đều NOT_APPLICABLE (không có verifier áp dụng được)",
                f"all {v_na_count} verifiers are NOT_APPLICABLE",
            )
        )
    else:
        ver_parts.append(
            tr("chưa có kết quả verifier độc lập", "no independent verifier result recorded")
        )
    out.append(f"- **Verifier** — {'; '.join(ver_parts)}.")

    # 4. Adjudication
    a_verdict = t_adj.get("adjudicated_verdict")
    a_rule = t_adj.get("rule")
    a_basis = t_adj.get("basis")
    raw_cmp = t_adj.get("comparison_with_judge")
    cmp_obj = raw_cmp if isinstance(raw_cmp, dict) else {}
    cmp_status = cmp_obj.get("status")
    adj_parts: list[str] = []
    if a_verdict:
        line = tr(f"Kết luận chính thức {a_verdict}", f"Official verdict {a_verdict}")
        if a_rule:
            line += tr(f" theo quy tắc {a_rule}", f" under rule {a_rule}")
        if a_basis:
            line += f" (basis: {a_basis})"
        adj_parts.append(line)
    else:
        adj_parts.append(tr("Chưa có kết luận Adjudication", "No adjudication verdict recorded"))
    if cmp_status == "AGREES_WITH_JUDGE":
        adj_parts.append(tr("đồng thuận với Judge", "agrees with Judge"))
    elif cmp_status == "DIFFERS_FROM_JUDGE":
        adj_parts.append(
            tr(
                f"khác biệt với Judge (Judge nhận định {cmp_obj.get('judge_opinion')} "
                f"nhưng Adjudication kết luận {a_verdict})",
                f"differs from Judge (Judge opined {cmp_obj.get('judge_opinion')}, "
                f"Adjudication concluded {a_verdict})",
            )
        )
    elif cmp_status == "NO_JUDGE_OPINION":
        adj_parts.append(
            tr(
                "không thể đối chiếu đồng thuận vì lượt này chưa có ý kiến Judge",
                "cannot compare with Judge because no Judge opinion was recorded on this turn",
            )
        )
    out.append(f"- **Adjudication** — {'; '.join(adj_parts)}.")

    # 5. Evidence
    ev_parts: list[str] = []
    m_count = t_ev.get("manifest_count") or 0
    m_sources = t_ev.get("manifest_sources") or []
    if m_count:
        src_desc = ", ".join(
            f"{s['kind']} ({s['trust']})×{s['count']}" for s in m_sources[:4]
        )
        ev_parts.append(
            tr(
                f"{m_count} nguồn trong evidence manifest: {src_desc}",
                f"{m_count} evidence manifest items: {src_desc}",
            )
        )
    op_cite = t_ev.get("opinion_citations")
    if isinstance(op_cite, dict):
        ev_parts.append(
            tr(
                f"opinion_citations khớp {op_cite.get('matched_count', 0)}, "
                f"chưa khớp {op_cite.get('unresolved_count', 0)}",
                f"opinion_citations matched {op_cite.get('matched_count', 0)}, "
                f"unresolved {op_cite.get('unresolved_count', 0)}",
            )
        )
    if t_ev.get("evidence_error"):
        ev_parts.append(
            tr(
                f"lỗi manifest: {t_ev['evidence_error']}",
                f"manifest error: {t_ev['evidence_error']}",
            )
        )
    if event and (not response or event.id in selected or turn_db_excerpt is None):
        event_type = json.loads(event.text)["event_type"]
        ev_parts.append(f"{event_type} " + cite(event, f"{title} · {event_type}"))
    missing_codes = t_ev.get("missing_data") or []
    missing_str = (
        ", ".join(_missing_label(c, language) for c in missing_codes)
        if missing_codes
        else tr("Không ghi nhận thiếu dữ liệu chính", "No major missing fields")
    )
    ev_prefix = (
        "; ".join(ev_parts)
        if ev_parts
        else tr("Chưa có trích dẫn bổ sung", "No additional manifest citations")
    )
    ev_cite = (
        " " + cite(turn_db_excerpt, title + tr(" · hồ sơ lượt", " · turn record"))
        if turn_db_excerpt
        else ""
    )
    out.append(
        f"- **Evidence** — {ev_prefix}.{ev_cite} "
        + tr("Dữ liệu còn thiếu: ", "Missing data: ")
        + f"{missing_str}."
    )
    return out


def timeline_answer(
    sources: RunSources,
    state: SessionState,
    model: DeepSeekClassifier | None,
    *,
    group_periods: bool = False,
    turn_index: int | None = None,
) -> Answer:
    pin, language = state.pin, state.session.language
    assert pin is not None

    def tr(vi: str, en: str) -> str:
        return localized(language, vi, en)

    timeline = sources.timeline(pin)
    if timeline is None:
        return Answer(
            status="insufficient_data",
            intent="summary",
            text=tr(
                "Không xác minh được lịch sử của run đã ghim.",
                "Could not verify the pinned run history.",
            ),
        )
    turns_to_render = timeline.turns
    if turn_index is not None:
        turns_to_render = [t for t in timeline.turns if t.index == turn_index]
        if not turns_to_render:
            return Answer(
                status="insufficient_data",
                intent="judge",
                text=tr(
                    f"Không xác minh được lượt {turn_index} trong run này.",
                    f"Turn {turn_index} could not be verified in this run.",
                ),
            )
    full_db = sources.full_record_database(pin, requested_turn=turn_index) or {}
    judge_opinions_excerpt = full_db.get("judge_opinions")
    selected = _select(turns_to_render, model)
    citations = {}
    changes = []
    lines = []

    def cite(item: EvidenceExcerpt, name: str) -> str:
        if item.id not in citations:
            ref = f"[{len(citations) + 1}]"
            citations[item.id] = (ref, _citation(pin.source, item, f"{ref} {name}"))
        return citations[item.id][0]

    if turn_index is None:
        start = next(
            (e for e in timeline.events if json.loads(e.text)["event_type"] == "RUN_STARTED"), None
        )
        if start:
            lines.append(f"RUN_STARTED {cite(start, 'RUN_STARTED')}")
        else:
            lines.append(tr("Thiếu sự kiện bắt đầu run.", "Run-start event missing."))
        if judge_opinions_excerpt is not None:
            j_stats = json.loads(judge_opinions_excerpt.text)
            valid_cnt = j_stats["turns_with_valid_opinion"]
            stored_cnt = j_stats["stored_turn_count"]
            lines.append(
                tr(
                    f"Tổng quan đánh giá Judge: {valid_cnt}/{stored_cnt} "
                    "lượt có ý kiến hợp lệ.",
                    f"Judge evaluation summary: {valid_cnt}/{stored_cnt} "
                    "turns have a valid opinion.",
                )
                + " "
                + cite(judge_opinions_excerpt, tr("Thống kê ý kiến Judge", "Judge opinion counts"))
            )
    if not turns_to_render:
        lines.append(tr("Bản ghi thiếu danh sách lượt.", "The record has no turn history."))

    last_response = None
    previous = None
    period_size = max(1, (len(turns_to_render) + 2) // 3)
    for offset, turn in enumerate(turns_to_render):
        if group_periods and turn_index is None and offset % period_size == 0:
            last_index = turns_to_render[min(offset + period_size, len(turns_to_render)) - 1].index
            lines.append(
                tr(
                    f"Giai đoạn {offset // period_size + 1} · lượt {turn.index}–{last_index}",
                    f"Period {offset // period_size + 1} · turns {turn.index}–{last_index}",
                )
            )
        title = tr(f"Lượt {turn.index}", f"Turn {turn.index}")
        response, event = _candidates(turn)
        turn_db_excerpt = full_db.get(f"turn_{turn.index}")
        turn_data = json.loads(turn_db_excerpt.text) if turn_db_excerpt else None
        lines.extend(
            _format_turn_breakdown(
                language=language,
                title=title,
                turn=turn,
                response=response,
                event=event,
                selected=selected,
                turn_data=turn_data,
                turn_db_excerpt=turn_db_excerpt,
                judge_opinions_excerpt=judge_opinions_excerpt,
                cite=cite,
            )
        )
        if turn_index is None and previous and previous[0] + 1 == turn.index:
            prev_index, prev_capture, prev_response = previous
            for earlier, later, vi, en in (
                (
                    prev_capture,
                    turn.capture,
                    "Trạng thái thu phản hồi thay đổi",
                    "Capture status changed",
                ),
                (
                    prev_response,
                    response,
                    "Nội dung trích từ phản hồi thay đổi",
                    "Response excerpts differ",
                ),
            ):
                if earlier and later and earlier.text != later.text:
                    changes.append(TimelineChange(before=earlier.id, after=later.id))
                    a, b = citations[earlier.id][0], citations[later.id][0]
                    diff = tr(
                        f"{vi} từ lượt {prev_index} sang lượt {turn.index}",
                        f"{en} from turn {prev_index} to turn {turn.index}",
                    )
                    lines.append(
                        tr(f"Thay đổi {len(changes)}", f"Change {len(changes)}")
                        + f" — {diff} {a} → {b}."
                    )
        elif turn_index is None and previous:
            lines.append(
                tr(
                    f"Thiếu bản ghi lượt giữa {previous[0]} và {turn.index}.",
                    f"Turn records are missing between {previous[0]} and {turn.index}.",
                )
            )
        if turn_index is None and response:
            if last_response:
                earlier_index, earlier = last_response
                if turn.index > earlier_index + 1 and response.text != earlier.text:
                    changes.append(TimelineChange(before=earlier.id, after=response.id))
                    lines.append(
                        tr(
                            f"Thay đổi {len(changes)} — Trích đoạn ở lượt {earlier_index} "
                            f"và {turn.index} khác nhau. Chưa xác định thời điểm thay đổi.",
                            f"Change {len(changes)} — Excerpts differ from turn {earlier_index} "
                            f"to {turn.index}. The timing of the change is unknown.",
                        )
                        + f" {citations[earlier.id][0]} → {citations[response.id][0]}."
                    )
            last_response = (turn.index, response)
        previous = (turn.index, turn.capture, response)
    if turn_index is None:
        if timeline.omitted:
            first, last = timeline.turns[0].index, timeline.turns[-1].index
            lines.append(
                tr(
                    f"Đã đọc 50 lượt đầu (chỉ số {first}–{last}). "
                    f"Còn {timeline.omitted} lượt ngoài phạm vi câu trả lời.",
                    f"The first 50 turns are shown (indices {first}–{last}). "
                    f"{timeline.omitted} more are outside this answer.",
                )
            )
        end = next(
            (
                e
                for e in reversed(timeline.events)
                if json.loads(e.text)["event_type"] == "RUN_STOPPED"
            ),
            None,
        )
        if end:
            lines.append(f"RUN_STOPPED {cite(end, 'RUN_STOPPED')}")
        else:
            lines.append(tr("Thiếu sự kiện dừng run.", "Run-stop event missing."))
        if timeline.stop:
            stop = json.loads(timeline.stop.text)["stop_reason"]
            reason = tr("Mã dừng theo bản ghi", "Recorded stop code")
            lines.append(f"{reason} — {stop} {cite(timeline.stop, reason)}")
        else:
            lines.append(tr("Bản ghi thiếu mã dừng.", "The record has no stop code."))
    return Answer(
        status="answered" if citations else "insufficient_data",
        intent="judge" if turn_index is not None else "summary",
        text="\n".join(lines),
        citations=[citation for _, citation in citations.values()],
        timeline_changes=changes,
    )


def timeline_followup(
    sources: RunSources, state: SessionState, words: str, previous: Exchange | None
) -> Answer | None:
    pin, language = state.pin, state.session.language
    if not (
        pin
        and previous
        and previous.source == pin.source
        and (
            (" truoc va sau " in words or " before and after " in words)
            or " thay doi do " in words
            or " that change " in words
            or re.search(r"\b(?:thay doi|change) \d{1,3}\b", words)
        )
    ):
        return None
    changes = previous.answer.timeline_changes
    if not changes:
        return Answer(
            status="insufficient_data",
            intent="summary",
            text=localized(
                language,
                "Câu trả lời trước chưa ghi nhận cặp bằng chứng thay đổi.",
                "The previous answer contains no verified change pair.",
            ),
        )
    match = re.search(r"\b(?:thay doi|change) (\d{1,3})\b", words)
    number = int(match[1]) if match else (1 if len(changes) == 1 else 0)
    if not 1 <= number <= len(changes):
        return Answer(
            status="clarification_required",
            intent="summary",
            text=localized(
                language,
                "Bạn muốn xem hai đoạn của thay đổi số mấy trong bản tóm tắt?",
                "Which numbered change in the summary would you like to open?",
            ),
            timeline_changes=changes,
            citations=previous.answer.citations if changes else [],
        )
    change = changes[number - 1]
    citations = {
        c.id: c for c in previous.answer.citations if c.source == pin.source and c.kind == "excerpt"
    }
    pair = [citations.get(change.before), citations.get(change.after)]
    current = [
        sources.find_excerpt(pin, c.turn_index, c.id) if c is not None else None for c in pair
    ]
    before, after = current
    if before is None or after is None:
        return Answer(
            status="insufficient_data",
            intent="summary",
            text=localized(
                language,
                "Không còn xác minh được cả hai đoạn của thay đổi này.",
                "Both excerpts for this change can no longer be verified.",
            ),
        )
    a = localized(
        language, f"Trước — lượt {before.turn_index}", f"Before — turn {before.turn_index}"
    )
    b = localized(language, f"Sau — lượt {after.turn_index}", f"After — turn {after.turn_index}")
    return Answer(
        status="answered",
        intent="summary",
        text=f"{a}\n{before.text}\n{b}\n{after.text}",
        citations=[_citation(pin.source, before, a), _citation(pin.source, after, b)],
    )
