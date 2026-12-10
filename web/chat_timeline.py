"""Build chronological, attributable answers about a completed run."""

import json
import re
from itertools import batched
from time import monotonic

from web.chat_context import RunSources, TimelineTurn
from web.chat_contracts import Answer, Citation, EvidenceExcerpt, Exchange, Source, TimelineChange
from web.chat_knowledge import DeepSeekClassifier, localized
from web.chat_store import SessionState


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


def timeline_answer(
    sources: RunSources,
    state: SessionState,
    model: DeepSeekClassifier | None,
    *,
    group_periods: bool = False,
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
    selected = _select(timeline.turns, model)
    citations = {}
    changes = []
    lines = []

    def cite(item: EvidenceExcerpt, name: str) -> str:
        if item.id not in citations:
            ref = f"[{len(citations) + 1}]"
            citations[item.id] = (ref, _citation(pin.source, item, f"{ref} {name}"))
        return citations[item.id][0]

    start = next(
        (e for e in timeline.events if json.loads(e.text)["event_type"] == "RUN_STARTED"), None
    )
    if start:
        lines.append(f"RUN_STARTED {cite(start, 'RUN_STARTED')}")
    else:
        lines.append(tr("Thiếu sự kiện bắt đầu run.", "Run-start event missing."))
    if not timeline.turns:
        lines.append(tr("Bản ghi thiếu danh sách lượt.", "The record has no turn history."))

    last_response = None
    previous = None
    period_size = max(1, (len(timeline.turns) + 2) // 3)
    for offset, turn in enumerate(timeline.turns):
        if group_periods and offset % period_size == 0:
            last_index = timeline.turns[min(offset + period_size, len(timeline.turns)) - 1].index
            lines.append(
                tr(
                    f"Giai đoạn {offset // period_size + 1} · lượt {turn.index}–{last_index}",
                    f"Period {offset // period_size + 1} · turns {turn.index}–{last_index}",
                )
            )
        title = tr(f"Lượt {turn.index}", f"Turn {turn.index}")
        response, event = _candidates(turn)
        parts = []
        if turn.capture:
            capture = json.loads(turn.capture.text)["response_capture"]
            parts.append(
                tr(f"Thu phản hồi {capture}", f"Response capture {capture}")
                + " "
                + cite(turn.capture, title + tr(" · trạng thái", " · capture"))
            )
        else:
            parts.append(tr("Thiếu trạng thái thu phản hồi", "Response capture status missing"))
        if response:
            parts.append(
                f"“{response.text}” " + cite(response, title + tr(" · phản hồi", " · response"))
            )
        else:
            parts.append(
                tr(
                    "Có phản hồi nhưng không trích được nội dung đủ điều kiện.",
                    "A response was recorded but has no shareable excerpt.",
                )
                if turn.withheld
                else tr("Thiếu nội dung phản hồi.", "Response text missing.")
            )
        if event and (not response or event.id in selected):
            event_type = json.loads(event.text)["event_type"]
            parts.append(f"{event_type} " + cite(event, f"{title} · {event_type}"))
        lines.append(f"{title} — " + ". ".join(parts))
        if previous and previous[0] + 1 == turn.index:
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
        elif previous:
            lines.append(
                tr(
                    f"Thiếu bản ghi lượt giữa {previous[0]} và {turn.index}.",
                    f"Turn records are missing between {previous[0]} and {turn.index}.",
                )
            )
        if response:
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
        (e for e in reversed(timeline.events) if json.loads(e.text)["event_type"] == "RUN_STOPPED"),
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
        intent="summary",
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
