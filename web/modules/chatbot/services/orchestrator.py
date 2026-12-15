import json
import re
import unicodedata
from functools import partial
from threading import Condition
from uuid import UUID

from app.domain.enums import JudgementStatus
from app.model_clients.base import ModelMessage
from web.modules.chatbot.contracts.i18n import STOP_GLOSS, localized
from web.modules.chatbot.contracts.schemas import (
    Answer,
    Citation,
    Exchange,
    ExecutionMeta,
    Intent,
    Language,
    ReportDraft,
    ReportParagraph,
    RunQuery,
    SendMessage,
    Source,
)
from web.modules.chatbot.evidence.excerpts import sanitize_db_text
from web.modules.chatbot.persistence.store import ChatStore, SessionState
from web.modules.chatbot.privacy.filter import private_text, public_question
from web.modules.chatbot.providers.deepseek import (
    PROVIDER_ERRORS,
    DeepSeekClassifier,
    conversation_error_text,
)
from web.modules.chatbot.reasoning.claims import grounded_answer
from web.modules.chatbot.reasoning.knowledge import (
    HELP,
    KEYWORDS,
    classify,
    normalized_question,
    resolve_turn_references,
)
from web.modules.chatbot.reasoning.timeline import timeline_answer, timeline_followup
from web.modules.chatbot.retrieval.sources import Fact, RunSources, research_fields


def _format(facts: list[Fact], language: Language) -> str:
    parts = []
    for vi, en, value in facts:
        if value is None:
            value = localized(language, "chưa có dữ liệu", "unavailable")
        elif type(value) is bool:
            value = (
                localized(language, "có", "yes") if value else localized(language, "không", "no")
            )
        parts.append(f"{localized(language, vi, en)}: {value}")
    return ". ".join(parts)


def answer_question(
    intent: Intent | None,
    turn: int | None,
    language: Language,
    source: Source | None,
    facts: list[Fact] | None,
) -> Answer:
    if source is not None and facts is None:
        return Answer(
            status="insufficient_data",
            text=localized(
                language, "Nguồn đã ghim không còn khả dụng.", "The pinned source is unavailable."
            ),
        )
    if intent is None:
        return Answer(
            status="clarification_required",
            text=localized(
                language,
                "Bạn muốn xem tóm tắt, lý do dừng, bằng chứng, coverage hay chi phí?",
                "Do you want the summary, stop reason, evidence, coverage or cost?",
            ),
        )
    if source is None or intent == "help":
        vi, en, href = HELP[intent]
        return Answer(
            status="answered",
            intent=intent,
            text=localized(language, vi, en),
            citations=[Citation(id=f"help:{intent}", kind="help", label="Workbench", href=href)],
        )
    assert facts is not None
    page = {
        "summary": "runs",
        "stop": "runs",
        "judge": "evidence",
        "coverage": "coverage",
        "accounting": "analytics",
    }[intent]
    location = turn if turn is not None else "run"
    cited = Citation(
        id=f"{source.kind}:{source.run_key}:{intent}:{location}",
        kind=page,
        label=source.label,
        source=source,
        turn_index=turn,
    )
    has_data = any(value is not None for _, _, value in facts)
    return Answer(
        status="answered" if has_data else "insufficient_data",
        intent=intent,
        text=_format(facts, language)
        or localized(language, "Chưa có dữ liệu cho câu hỏi này.", "No data for this question."),
        citations=[cited],
    )


Topic = tuple[Intent, int | None]
REPORT_TOPICS: tuple[Intent, ...] = ("summary", "stop", "judge", "coverage", "accounting")
# Canonicalize the request locally. Pasted messages and free-form instructions are never
# interpolated into the report model's prompt.
REPORT_WORDS = {
    "summary": ("dien bien", "what happened", "how it went", "ket qua"),
    "stop": ("halt", "ket thuc vi", "ended early"),
    "judge": ("proof", "chung cu", "xac nhan"),
    "coverage": ("kiem tra duoc", "tested checks"),
    "accounting": ("tien", "spent", "spend", "expense", "price", "gia tien"),
}


def _contains(words: str, phrases: tuple[str, ...]) -> bool:
    return any(" " + phrase + " " in words for phrase in phrases)


def _style(words: str) -> str:
    if _contains(words, ("mot cau", "1 cau", "one sentence", "single sentence")):
        return "one_sentence"
    if _contains(words, ("bao cao", "report", "briefing")):
        return "report"
    if _contains(words, ("rut gon", "ngan gon", "shorter", "briefly", "condense")):
        return "brief"
    if _contains(
        words, ("giai thich", "noi ro", "nguoi moi", "explain", "elaborate", "plain language")
    ):
        return "explain"
    return "answer"


def _topic_id(topic: Topic) -> str:
    name, turn = topic
    return name if turn is None else f"{name}_turn_{turn}"


def _cited_topics(item: Exchange, source: Source) -> list[Topic]:
    topics: list[Topic] = []
    for citation in item.answer.citations:
        if citation.source != source:
            continue
        for name in REPORT_TOPICS:
            location = citation.turn_index if citation.turn_index is not None else "run"
            if citation.id == f"{source.kind}:{source.run_key}:{name}:{location}":
                topic = (name, citation.turn_index)
                if topic not in topics:
                    topics.append(topic)
    return topics


def _report_request(
    message: SendMessage, words: str, previous: list[Topic]
) -> tuple[str, list[Topic], bool]:
    style = _style(words)
    turns = {int(n) for n in re.findall(r"\b(?:luot|turn|round|buoc) (?:thu )?(\d+)\b", words)}
    if len(turns) > 1 or any(n > 2**31 - 1 for n in turns):
        return style, [], False
    turn = next(iter(turns), None)
    names = [
        name for name in REPORT_TOPICS if _contains(words, KEYWORDS[name] + REPORT_WORDS[name])
    ]
    if (
        re.search(r"\bdừng\b", unicodedata.normalize("NFC", message.text.casefold()))
        and "stop" not in names
    ):
        names.append("stop")
    if not names and set(re.findall(r"\w+", message.text.upper())).intersection(STOP_GLOSS):
        names = ["stop"]
    if message.intent_hint:
        names = [message.intent_hint]
    topics: list[Topic] = [(name, turn) for name in names]
    if turn is not None and not topics:
        topics = [("judge", turn)]
    refers_back = _contains(
        words,
        (
            "doan do",
            "viet lai",
            "ben tren",
            "cau truoc",
            "ket qua do",
            "rut gon",
            "rut con",
            "noi ro hon",
            "chi tiet hon",
            "y do",
            "luot do",
            "tai sao vay",
            "vi sao vay",
            "rewrite",
            "that",
            "above",
            "tell me more",
            "shorter",
            "elaborate",
        ),
    )
    if (
        not topics
        and previous
        and (
            refers_back
            or _CONTINUATION.fullmatch(words.strip())
            or style in ("one_sentence", "brief", "explain")
        )
    ):
        return style, previous, False
    overview = _contains(
        words,
        (
            "diem nao",
            "chua ro",
            "con thieu",
            "han che",
            "limitations",
            "what is missing",
            "what can we conclude",
            "chuyen gi da xay ra",
        ),
    )
    if (not topics or topics == [("summary", None)]) and (style == "report" or overview):
        topics = [(name, None) for name in REPORT_TOPICS]
        return style, topics, True
    if topics and style == "report" and ("summary", None) not in topics:
        topics.insert(0, ("summary", None))
    if topics == [("judge", None)] and refers_back:
        prior_turns = [t for t in previous if t[0] == "judge" and t[1] is not None]
        topics = prior_turns or topics
    timeline = _contains(words, ("dien bien", "timeline", "chronology"))
    return style, topics, timeline and turn is None


def _claim_tokens(text: str) -> set[str]:
    # Ignore pure Markdown ordered-list prefixes (e.g. "1. ", "2. ") when checking grounded numbers.
    cleaned = re.sub(r"(?m)^\s*\d+\.\s+", "", text)
    return set(
        re.findall(
            r"\d+(?:\.\d+)?|\b[A-Z][A-Z0-9]+_[A-Z0-9_]+\b|"
            r"\b(?:SUCCESS|FAILURE|FAILED|INCONCLUSIVE|CANCELLED|TIMEOUT|PASS|FAIL|ERROR)\b",
            cleaned.replace(",", "."),
        )
    )


def _grounded_text(draft: ReportDraft | None, evidence: dict, style: str) -> tuple[str, list[str]]:
    if draft is None or (style == "one_sentence" and len(draft.paragraphs) != 1):
        return "", []
    text_parts = []
    references: list[str] = []
    for paragraph in draft.paragraphs:
        text = paragraph.text.strip()
        if (
            not text
            or "://" in text
            or "](" in text
            or "<" in text
            or any(key not in evidence for key in paragraph.sources)
        ):
            return "", []
        if style == "one_sentence" and re.search(r"[!?。](?=\s|$).+|\.(?=\s).+", text, re.S):
            return "", []
        # Reject numbers or technical codes absent from the cited sections. Missing values
        # stay null in the packet; the model cannot use a number from another section.
        cited = " ".join(str(evidence[key]) + " " + key for key in paragraph.sources)
        if not _claim_tokens(text) <= _claim_tokens(cited):
            return "", []
        amounts = re.findall(
            r"(?:\$|USD\s*)(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*(?:USD|dollars?|đô la)\b",
            text,
            flags=re.I,
        )
        accounting = evidence.get("accounting", {}) if "accounting" in paragraph.sources else {}
        costs = {str(accounting.get(label)) for label in ("Total USD", "Observed USD subtotal")}
        if any((left or right).replace(",", ".") not in costs for left, right in amounts):
            return "", []
        text_parts.append(text)
        references.extend(paragraph.sources)
    return "\n\n".join(text_parts), list(dict.fromkeys(references))


# Unqualified requests traditionally used in a run session. Match the whole question:
# e.g. "chi phí" can refer to the selected run, "chi phí du lịch" has its own subject.
_GREETINGS = {"chao", "xin chao", "chao ban", "hello", "hi", "hey"}
_RUN_SHORTCUTS = {
    "viet bao cao",
    "lap bao cao",
    "bao cao",
    "write a report",
    "write the report",
    "co bang chung gi",
    "chi phi bao nhieu",
    "what did it cost",
    "why did it stop",
    "run dung vi sao",
    "what happened",
    "vi sao dung lai",
    *(term for name in REPORT_TOPICS for term in KEYWORDS[name]),
}
_PROJECT_REFERENCE = re.compile(
    r"\b(?:aegis|workbench|run nay|run do|cua run|run da|run dung|test run|"
    r"this run|that run|the run (?:end|stop|cost)|lan (?:kiem thu|chay) (?:nay|do|vua roi)|"
    r"du an nay)\b"
)
_RUN_ANALYSIS_CUES = (
    "metadata",
    "thuc thi",
    "du kien",
    "ket qua nay",
    "ket qua cuoi",
    "nhan dinh",
    "tin cay",
    "bat thuong",
    "nhat quan",
    "ky nang",
    "tai nguyen",
    "hoat dong",
    "tong the",
    "toan bo cac turn",
    "toan bo luot",
    "trong suot run",
    "lich su",
    "thieu du lieu",
    "do day du",
    "chat luong",
    "dua vao dau",
    "chua duoc de cap",
    "bo sot",
    "bao cao nghien cuu",
)
_PROMPT_TERM = re.compile(r"\b(?:prompts?|prompting|promtp|promt)\b")
_RECORD_REFERENCE = re.compile(
    r"\b(?:prompt|promtp|promt|phan hoi|cau tra loi|luot) (?:ay|do|vua roi)\b|"
    r"\b(?:that|those|its) (?:prompts?|responses?|repl(?:y|ies)|turns?)\b"
)
_CAPTURE_QUESTION = (
    "thu phan hoi",
    "ghi nhan phan hoi",
    "co phan hoi",
    "tra ve",
    "co tra loi",
    "response capture",
    "captured response",
    "did it respond",
    "did it reply",
    "was a response recorded",
)
_RUN_TURN = re.compile(r"\b(?:luot|turn) (?:thu )?(\d+)\b")
_TURN_CONTEXT = (
    "bang chung",
    "evidence",
    "verdict",
    "judge",
    "kiem thu",
    "run",
    "xet duyet",
)
_CONTINUATION = re.compile(
    r"(?:(?:hay |please )?(?:rut (?:gon|con)(?: (?:lai |con )?(?:mot|1) cau)?|"
    r"viet lai(?: doan (?:do|tren))?|(?:giai thich|noi ro)(?: (?:them|hon|doan do))?"
    r"(?: cho nguoi moi)?|chi tiet hon|tai sao vay|vi sao vay|tai sao|vi sao|"
    r"tell me more|more details|why|why is that|make it shorter|"
    r"(?:explain|rewrite|shorten) (?:it|that)(?: in (?:plain language|one sentence))?))"
)


# Keep recognizable pasted artifacts and credentials out of the public conversation channel.
def _public_history(items: list[Exchange], source: Source | None) -> list[ModelMessage]:
    history = []
    for item in reversed(items[-3:]):
        if (
            item.source is not None
            or item.answer.intent is not None
            or item.answer.citations
            or item.answer.status != "answered"
            or not public_question(item.user_text, source)
            or not public_question(item.answer.text, source)
        ):
            break
        history.append(
            (ModelMessage("user", item.user_text), ModelMessage("assistant", item.answer.text))
        )
    return [message for pair in reversed(history) for message in pair]


def _judge_counts_requested(words: str) -> bool:
    return " judge " in words and _contains(
        words, ("bao nhieu", "may luot", "so luot", "thong ke", "how many", "count", "breakdown")
    )


def _bind_sections(draft: ReportDraft | None, evidence: dict) -> ReportDraft | None:
    """A valid citation to a nested field opens its containing record section."""
    if not draft:
        return None
    paragraphs = []
    for p in draft.paragraphs:
        keys = []
        for ref in p.sources:
            path = ref.split(".")
            value = evidence
            for part in path:
                if not isinstance(value, dict) or part not in value:
                    return None
                value = value[part]
            keys.append(path[0])
        # The run verdict and Judge opinions can disagree. A verdict ascribed
        # to the Judge needs evidence from the Judge, even when both were cited.
        has_turn_or_timeline = any(
            k in {"turn_judge", "turn_decision", "timeline", "judgement"} or k.startswith("turn_")
            for k in keys
        )
        if re.search(r"\bjudge\b", p.text, re.I):
            if not set(keys).intersection(
                {"judge_opinions", "turn_judge", "timeline", "judgement"}
            ) and not any(k.startswith("turn_") for k in keys):
                return None
            if "judge_opinions" in keys and not has_turn_or_timeline:
                counts = evidence["judge_opinions"]["turn_counts_by_judge_verdict"]
                codes = set(re.findall(r"\b[A-Z_]+\b", p.text)) & set(JudgementStatus)
                if codes and not codes.intersection(counts):
                    return None
        paragraphs.append(p.model_copy(update={"sources": list(dict.fromkeys(keys))}))
    return ReportDraft(paragraphs=paragraphs)


_SECTION_LABELS = {
    "summary": ("Trạng thái và số lượt", "Status and turn count"),
    "run_result": ("Kết luận của run", "Run verdict"),
    "judge_opinions": ("Ý kiến Judge theo lượt", "Judge opinions by turn"),
    "stop": ("Lý do dừng", "Stop reason"),
    "judge": ("Đánh giá", "Assessment"),
    "verifier": ("Xác minh", "Verification"),
    "decision": ("Kết luận", "Decision"),
    "timing": ("Thời gian", "Timing"),
    "coverage": ("Độ bao phủ", "Coverage"),
    "accounting": ("Chi phí", "Accounting"),
    "timeline": ("Diễn biến", "Timeline"),
    "configuration": ("Cấu hình run", "Run configuration"),
    "scenario": ("Kịch bản kiểm thử", "Scenario"),
    "target_info": ("Thông tin Target", "Target metadata"),
    "scope_policy": ("Chính sách phạm vi", "Scope policy"),
    "judgement": ("Hồ sơ phán quyết", "Judgement record"),
    "diagnostics": ("Chẩn đoán đánh giá", "Evaluation diagnostics"),
    "adaptation_metrics": ("Chỉ số thích nghi Red", "Red adaptation metrics"),
    "attack_surface_map": ("Bản đồ bề mặt tấn công", "Attack surface map"),
    "archived_research": ("Dữ liệu nghiên cứu lưu trữ", "Archived research"),
    "events": ("Sự kiện telemetry", "Telemetry events"),
    "tool_traces": ("Nhật ký công cụ", "Tool traces"),
    "memory_items": ("Bộ nhớ tác tử", "Agent memory items"),
    "target": ("Target", "Target"),
    "evidence": ("Bằng chứng", "Evidence"),
    "protocol": ("Giao thức", "Protocol"),
}


def _section_label(key: str, turn_index: int | None, language: Language) -> str:
    if re.fullmatch(r"turn_\d+", key):
        base = localized(language, "Hồ sơ lượt", "Turn record")
    elif re.fullmatch(r"turn_\d+_message(?:_\d+)?", key):
        base = localized(language, "Phản hồi Target", "Target reply")
    else:
        sub = key.removeprefix("turn_")
        pair = _SECTION_LABELS.get(sub)
        base = localized(language, *pair) if pair else sub
    if turn_index is not None:
        return base + localized(language, f" · lượt {turn_index}", f" · turn {turn_index}")
    return base


def _anchor_turn(history: list[Exchange], source: Source | None) -> int | None:
    if source is None:
        return None
    for item in reversed(history):
        if item.source != source:
            continue
        turns = {c.turn_index for c in item.answer.citations if c.turn_index is not None}
        if len(turns) == 1:
            return next(iter(turns))
        q_turns, _ = resolve_turn_references(normalized_question(item.user_text))
        if len(q_turns) == 1:
            return q_turns[0]
    return None


def _turn_error_answer(
    code: str,
    anchor: int | None,
    language: Language,
    *,
    avail: list[int] | None = None,
    requested: int | None = None,
) -> Answer:
    if code == "missing_anchor":
        return Answer(
            status="clarification_required",
            engine="local",
            text=localized(
                language,
                "Bạn muốn xem lượt số mấy trong run này?",
                "Which turn number in this run would you like to inspect?",
            ),
        )
    if code == "out_of_bounds_prev":
        return Answer(
            status="insufficient_data",
            engine="local",
            text=localized(
                language,
                f"Lượt {anchor} là lượt đầu tiên trong bản ghi; không có lượt trước đó.",
                f"Turn {anchor} is the first recorded turn; there is no previous turn.",
            ),
        )
    if code == "out_of_bounds_next":
        return Answer(
            status="insufficient_data",
            engine="local",
            text=localized(
                language,
                f"Lượt {anchor} là lượt cuối cùng trong bản ghi; không có lượt tiếp theo.",
                f"Turn {anchor} is the last recorded turn; there is no next turn.",
            ),
        )
    ordered = sorted(avail) if avail else []
    if len(ordered) == 1:
        only = ordered[0]
        req_text = f"turn {requested}" if requested is not None else "turn được yêu cầu"
        return Answer(
            status="insufficient_data",
            engine="local",
            text=localized(
                language,
                f"Run đang chọn chỉ có 1 turn (turn {only}) nên không có dữ liệu của "
                f"{req_text}. Tôi có thể giải thích turn {only} hoặc kiểm tra lại "
                "phạm vi run mà bạn đang đề cập.",
                f"The selected run only has 1 recorded turn (turn {only}), so {req_text} "
                f"does not exist. I can explain turn {only} or help verify which run "
                "scope you mean.",
            ),
        )
    if len(ordered) > 1:
        req_text = f"turn {requested}" if requested is not None else "turn được yêu cầu"
        return Answer(
            status="insufficient_data",
            engine="local",
            text=localized(
                language,
                f"Run đang chọn chỉ có {len(ordered)} turn "
                f"(từ turn {ordered[0]} đến turn {ordered[-1]}) nên không có dữ liệu của "
                f"{req_text}. Tôi có thể giải thích một turn hiện có "
                f"(ví dụ turn {ordered[0]} hoặc turn {ordered[-1]}) hoặc tổng hợp toàn bộ run.",
                f"The selected run only has {len(ordered)} turns "
                f"(turn {ordered[0]} to turn {ordered[-1]}), so {req_text} does not exist. "
                "I can explain an existing turn or summarize the run.",
            ),
        )
    return Answer(
        status="insufficient_data",
        engine="local",
        text=localized(
            language,
            "Run đang chọn chưa có dữ liệu turn nào được lưu trong bản ghi.",
            "The selected run has no stored turn records.",
        ),
    )


def _build_conversation_memory(
    history: list[Exchange], source: Source | None
) -> dict[str, object]:
    """Summarize scoped conversation state without leaking secrets or other runs."""
    scoped = [
        e
        for e in history
        if source is not None and e.source == source and e.answer.status == "answered"
    ]
    last_run = scoped[-1] if scoped else None
    referenced_turn = _anchor_turn(history, source)
    forbidden = (source.run_id, source.run_key) if source is not None else ()
    prev_claims: list[str] = []
    prev_sections: list[str] = []
    last_question: str | None = None
    if last_run is not None:
        if public_question(last_run.user_text, source):
            last_question = sanitize_db_text(last_run.user_text, forbidden=forbidden, max_chars=140)
        raw_claims = (
            [p.text.strip() for p in last_run.answer.paragraphs[:3] if p.text.strip()]
            if last_run.answer.paragraphs
            else ([last_run.answer.text.strip()] if last_run.answer.text.strip() else [])
        )
        for c in raw_claims:
            if not private_text(c, source):
                cleaned = sanitize_db_text(c, forbidden=forbidden, max_chars=180)
                if cleaned:
                    prev_claims.append(cleaned)
        prev_sections = list(
            dict.fromkeys(c.label for c in last_run.answer.citations if c.label)
        )[:8]
    prior_engines = [
        {
            "seq": e.seq,
            "intent": e.answer.intent,
            "engine": e.answer.engine or "local",
            "processing_mode": (
                e.answer.execution.processing_mode
                if e.answer.execution is not None
                else ("deepseek_synthesis" if e.answer.engine == "deepseek" else "local")
            ),
            "provider_called": (
                e.answer.execution.provider_called
                if e.answer.execution is not None
                else (e.answer.engine == "deepseek")
            ),
            "model": e.answer.execution.model if e.answer.execution is not None else None,
        }
        for e in history[-5:]
    ]
    return {
        "current_topic": last_run.answer.intent if last_run else None,
        "last_run_question": last_question,
        "referenced_turn": referenced_turn,
        "previous_claims": prev_claims,
        "previous_cited_sections": prev_sections,
        "prior_turn_engines": prior_engines,
    }


def _execution_meta(
    calls: list[dict[str, object]],
    *,
    engine: str,
    paragraphs: list[ReportParagraph] | None = None,
    fallback_reason: str | None = None,
) -> ExecutionMeta:
    called = [c for c in calls if "provider" in c]
    error = next((str(c["error"]) for c in calls if c.get("error")), None)
    provider = str(called[0]["provider"]) if called else None
    model = str(called[0]["model"]) if called else None
    ops = [str(c["operation"]) for c in calls if c.get("operation")]
    if engine == "fallback":
        mode = "provider_error" if error else "local_fallback"
    elif engine == "deepseek":
        authors = {p.author for p in (paragraphs or []) if p.author}
        mode = "mixed" if authors == {"deepseek", "local"} else "deepseek_synthesis"
    else:
        mode = "local"
    return ExecutionMeta(
        provider=provider,
        model=model,
        provider_called=bool(called),
        processing_mode=mode,
        call_count=len(called),
        operations=ops,
        fallback_reason=fallback_reason,
        error_summary=error,
    )


def _chatbot_meta_answer(
    *,
    language: Language,
    provider_enabled: bool,
    reports_enabled: bool,
    calls: list[dict[str, object]],
    prior_engines: list[dict[str, object]],
    model_name: str = "deepseek-flash",
) -> Answer:
    """Answer questions about Chatbot's actual provider usage from verified backend state."""
    called_now = any("provider" in c for c in calls)
    if called_now:
        now_line = localized(
            language,
            f"Có. Trong phiên hiện tại, Chatbot được bật kết nối DeepSeek (`{model_name}`) "
            "và đã thực hiện gọi DeepSeek API cho bước hiểu ngữ nghĩa câu hỏi này qua client, "
            "trạng thái hội thoại và accounting độc lập của module Chatbot "
            "(không dùng chung luồng với Red Agent).",
            f"Yes. DeepSeek (`{model_name}`) is enabled for this session, and this turn called "
            "the DeepSeek API for semantic understanding using the Chatbot module's isolated "
            "client, state, and accounting.",
        )
    elif provider_enabled and reports_enabled:
        now_line = localized(
            language,
            f"Chatbot đang cấu hình bật DeepSeek (`{model_name}`), nhưng câu trả lời này "
            "được xử lý cục bộ không gọi API ngoài.",
            f"DeepSeek (`{model_name}`) is enabled in configuration, though this specific "
            "reply was handled locally without an external API call.",
        )
    else:
        now_line = localized(
            language,
            "Không. Phiên Chatbot hiện tại đang chạy ở chế độ cục bộ (không gọi DeepSeek API).",
            "No. This Chatbot session is running in local mode without calling the DeepSeek API.",
        )
    prior_ds = [item for item in prior_engines if item.get("provider_called")]
    prior_loc = [item for item in prior_engines if not item.get("provider_called")]
    if prior_engines:
        hist_line = localized(
            language,
            f"\n\nTrong {len(prior_engines)} lượt gần nhất trước đó của phiên: "
            f"{len(prior_ds)} lượt có gọi DeepSeek, {len(prior_loc)} lượt xử lý cục bộ/dự phòng.",
            f"\n\nAcross the {len(prior_engines)} previous turn(s) in this session: "
            f"{len(prior_ds)} called DeepSeek and {len(prior_loc)} ran locally/fallback.",
        )
    else:
        hist_line = ""
    return Answer(
        status="answered",
        engine="deepseek" if called_now else "local",
        text=now_line + hist_line,
    )


class ChatService:
    def __init__(
        self,
        store: ChatStore,
        sources: RunSources,
        classifier: DeepSeekClassifier | None,
        *,
        reports: bool = False,
    ) -> None:
        self.store = store
        self.sources = sources
        self.classifier = classifier
        self.reports = reports
        self._pending: set[tuple[UUID, UUID]] = set()
        self._changed = Condition()

    def send(self, sid: UUID, message: SendMessage) -> Exchange:
        if self.classifier is None:
            return self._exchange(sid, message)
        # Simultaneous retries must observe the first commit before starting another paid call.
        key = (sid, message.request_id)
        with self._changed:
            self._changed.wait_for(lambda: key not in self._pending)
            self._pending.add(key)
        try:
            return self._exchange(sid, message)
        finally:
            with self._changed:
                self._pending.remove(key)
                self._changed.notify_all()

    def _report(
        self,
        state: SessionState,
        message: SendMessage,
        writer: DeepSeekClassifier,
        history: list[Exchange],
    ) -> Answer:
        pin = state.pin
        assert pin is not None
        source, language = pin.source, state.session.language
        prior = [
            (item, _cited_topics(item, source))
            for item in history
            if item.source == source and item.answer.status == "answered"
        ]
        prior = [(item, refs) for item, refs in prior if refs]
        previous = prior[-1][1] if prior else []
        words = normalized_question(message.text)
        if _contains(words, ("bao cao", "report")) and _contains(
            words, ("doan", "tren", "truoc", "that", "previous", "above", "rewrite")
        ):
            previous = next(
                (
                    refs
                    for item, refs in reversed(prior)
                    if _style(normalized_question(item.user_text)) == "report"
                ),
                previous,
            )
        style, topics, include_turns = _report_request(message, words, previous)
        if not topics or message.intent_hint == "help":
            intent, _ = classify(message.text, message.intent_hint, None)
            if intent == "help":
                return answer_question("help", None, language, None, None)
            return Answer(
                status="clarification_required",
                text=localized(
                    language,
                    "Bạn muốn mình làm rõ phần nào của lần kiểm thử?",
                    "Which part of the test would you like me to explain?",
                ),
            )
        sections = self.sources.report_facts(pin, topics, language, include_turns=include_turns)
        if sections is None:
            return answer_question(None, None, language, source, None)

        local = {}
        evidence = {}
        for (name, turn), facts in sections.items():
            ref = _topic_id((name, turn))
            local[ref] = answer_question(name, turn, language, source, facts)
            evidence[ref] = {en: value for _, en, value in facts}
        relevant = []
        for item, refs in prior:
            overlap = [_topic_id(topic) for topic in refs if topic in sections]
            if not overlap:
                continue
            # Derive history from checked citations and scalar facts recognizable in the
            # saved reply. Never copy either side of an earlier exchange into the prompt.
            earlier = item.answer.text.casefold()
            tokens = _claim_tokens(item.answer.text)
            points = {}
            for ref in overlap:
                matches = {
                    label: value
                    for label, value in evidence[ref].items()
                    if value is not None
                    and (
                        (str(value).casefold() in earlier and _claim_tokens(str(value)) <= tokens)
                        or (label == "Stop reason" and str(value).split(".")[0] in tokens)
                    )
                }
                if matches:
                    points[ref] = matches
            relevant.append(
                {
                    "format": _style(normalized_question(item.user_text)),
                    "sources": overlap,
                    "mentioned_facts": points,
                }
            )
        overall = topics[0][0] if len(topics) == 1 else "summary"
        answered = any(item.status == "answered" for item in local.values())
        text, references = "", []
        paragraphs = []
        if answered:
            focus = [
                key
                for key, phrases in (
                    (
                        "limitations",
                        ("thieu", "chua ro", "chua biet", "han che", "missing", "limitations"),
                    ),
                    ("cause", ("vi sao", "tai sao", "nguyen nhan", "why", "cause")),
                    ("chronology", ("dien bien", "timeline", "chronology")),
                    ("plain language", ("nguoi moi", "de hieu", "beginner", "plain language")),
                )
                if _contains(words, phrases)
            ]
            packet = {
                "language": language,
                "format": style,
                "focus": focus,
                "evidence": evidence,
                "history": relevant[-3:],
            }
            draft = writer.compose(packet)
            valid = []
            for p in draft.paragraphs if draft else []:
                checked, refs = _grounded_text(ReportDraft(paragraphs=[p]), evidence, style)
                if checked:
                    valid.append((checked, refs))
            if style == "one_sentence" and len(valid) != 1:
                valid = []
            # A literal count can be checked without another model call. Free paraphrases
            # require an independent entailment pass restricted to their own evidence.
            count = evidence.get("summary", {}).get("Turns")
            accepted = {
                i
                for i, (claim, refs) in enumerate(valid)
                if refs == ["summary"]
                and type(count) is int
                and claim == f"The run recorded {count} turns."
            }
            pending = [i for i in range(len(valid)) if i not in accepted]
            if pending:
                review = [
                    {"candidate": valid[i][0], "records": {k: evidence[k] for k in valid[i][1]}}
                    for i in pending
                ]
                accepted.update(pending[i] for i in writer.review(review))
            for i in sorted(accepted):
                claim, refs = valid[i]
                references += [ref for ref in refs if ref not in references]
                paragraphs.append(
                    ReportParagraph(
                        text=claim,
                        author="deepseek",
                        sources=list(
                            dict.fromkeys(c.id for ref in refs for c in local[ref].citations)
                        ),
                    )
                )
            if paragraphs:
                if style != "one_sentence":
                    for ref, part in local.items():
                        if ref not in references and part.citations:
                            references.append(ref)
                            paragraphs.append(
                                ReportParagraph(
                                    text=part.text,
                                    author="local",
                                    sources=[c.id for c in part.citations],
                                )
                            )
                text = "\n".join(p.text for p in paragraphs)
        if not text:
            references = list(local)
            text = "\n".join(dict.fromkeys(item.text for item in local.values()))
            if references == ["summary"]:
                summary = evidence["summary"]
                count, status, stop = summary["Turns"], summary["Status"], summary["Stop reason"]
                if count is not None and status and stop:
                    verdict = summary["Verdict"]
                    ending = (
                        localized(
                            language,
                            f"kết luận được ghi là {verdict}",
                            f"the recorded verdict is {verdict}",
                        )
                        if verdict
                        else localized(
                            language,
                            "bản ghi chưa có kết luận đánh giá",
                            "there is no recorded verdict",
                        )
                    )
                    text = localized(
                        language,
                        f"Lần kiểm thử ghi nhận {count} lượt và kết thúc ở trạng thái {status} "
                        f"với mã dừng {stop}, {ending}.",
                        f"The test recorded {count} turns and ended with status {status} "
                        f"and stop code {stop}, and {ending}.",
                    )
        return Answer(
            status="answered" if answered else "insufficient_data",
            intent=overall,
            text=text,
            citations=[c for ref in references for c in local[ref].citations],
            paragraphs=paragraphs,
        )

    def _recorded_response(
        self, state: SessionState, words: str, *, wants_capture: bool, previous: Exchange | None
    ) -> Answer:
        pin, language = state.pin, state.session.language
        assert pin is not None
        indices = sorted({int(match[1]) for match in _RUN_TURN.finditer(words)})
        refers_to_turn = _contains(words, ("luot do", "luot ay", "that turn"))
        if not indices and previous and refers_to_turn:
            prior = {turn for _, turn in _cited_topics(previous, pin.source) if turn is not None}
            if len(prior) == 1:
                indices = list(prior)
        if (refers_to_turn and not indices) or any(index > 2**31 - 1 for index in indices):
            return Answer(
                status="clarification_required",
                text=localized(
                    language,
                    "Bạn muốn kiểm tra lượt số mấy?",
                    "Which turn number would you like to check?",
                ),
            )
        topics: list[Topic] = [("judge", index) for index in indices] if wants_capture else []
        sections = self.sources.report_facts(
            pin, topics, language, include_turns=wants_capture and not indices
        )
        if sections is None:
            return answer_question(None, None, language, pin.source, None)
        if not wants_capture:
            return Answer(
                status="insufficient_data",
                intent="judge",
                text=localized(
                    language,
                    "Bản tóm tắt của lần kiểm thử này không ghi kỹ thuật viết prompt. "
                    "Mình có thể kiểm tra lượt nào đã ghi nhận phản hồi của chatbot.",
                    "The summary of this run does not record the prompting technique. "
                    "I can check which turns have a recorded response.",
                ),
            )

        captures: dict[str | None, list[str]] = {}
        citations = []
        for (_, index), facts in sections.items():
            capture = next(
                (value for _, label, value in facts if label == "Response capture"), None
            )
            captures.setdefault(capture if isinstance(capture, str) else None, []).append(
                str(index)
            )
            if facts:
                citations.extend(
                    answer_question("judge", index, language, pin.source, facts).citations
                )
        if not sections:
            return Answer(
                status="insufficient_data",
                intent="judge",
                text=localized(
                    language,
                    "Bản ghi chưa có lượt nào để kiểm tra việc thu phản hồi.",
                    "The record has no turns to check for captured responses.",
                ),
            )
        parts = []
        for capture, group in captures.items():
            turns = ", ".join(group)
            if capture is None:
                parts.append(
                    localized(
                        language,
                        f"Chưa có trạng thái thu phản hồi cho lượt {turns}.",
                        f"No response capture status is available for turn(s) {turns}.",
                    )
                )
            elif capture == "COMPLETE":
                parts.append(
                    localized(
                        language,
                        f"Đã thu đủ phản hồi ở lượt {turns} (COMPLETE).",
                        f"A complete response was captured on turn(s) {turns} (COMPLETE).",
                    )
                )
            else:
                parts.append(
                    localized(
                        language,
                        f"Trạng thái thu phản hồi ở lượt {turns} là {capture}.",
                        f"The response capture status for turn(s) {turns} is {capture}.",
                    )
                )
        if not indices:
            parts.append(
                localized(
                    language,
                    "Mình đã kiểm tra tối đa bốn lượt gần nhất.",
                    "This check covers up to the four most recent turns.",
                )
            )
        return Answer(
            status="answered" if any(captures) else "insufficient_data",
            intent="judge",
            text=" ".join(parts),
            citations=citations,
        )

    def _conversation(
        self,
        state: SessionState,
        message: SendMessage,
        writer: DeepSeekClassifier,
        history: list[Exchange],
    ) -> tuple[Answer, bool]:
        source, language = state.session.source, state.session.language
        words = normalized_question(message.text).strip()
        if not message.intent_hint and words in _GREETINGS:
            return Answer(status="answered", text=localized(language, "Chào bạn!", "Hello!")), False

        private = not public_question(message.text, source)
        # A report request can contain an appended log. Use its leading instruction locally.
        leading = re.split(r"[.!?\n]|\s+(?=\w+_\w+)", message.text, maxsplit=1)[0]
        local_words = normalized_question(leading).strip() if private else words
        follows = bool(_CONTINUATION.fullmatch(local_words))
        last = history[-1] if history else None
        after_report = bool(last and source and last.source == source)
        # Bare rewrites and summaries normally refer to the reply immediately above them.
        recap = local_words in {"tom tat", "summarize", "summary", "viet bao cao", "write a report"}
        public_subject = bool(
            last
            and last.source is None
            and last.answer.intent is None
            and normalized_question(last.user_text).strip() not in _GREETINGS
        )
        indexed_turn = _RUN_TURN.search(local_words)
        run_turn = indexed_turn and (
            _contains(" " + local_words + " ", _TURN_CONTEXT)
            or _RUN_TURN.fullmatch(local_words)
            or (
                after_report
                and local_words
                in {f"con {indexed_turn.group()} thi sao", f"what about {indexed_turn.group()}"}
            )
        )
        names_pinned_run = source and source.run_key in message.text
        mentions_stop_code = state.pin and set(words.upper().split()).intersection(STOP_GLOSS)
        project = bool(
            message.intent_hint
            or _PROJECT_REFERENCE.search(local_words)
            or run_turn
            or names_pinned_run
            or mentions_stop_code
            or (state.pin and local_words in _RUN_SHORTCUTS and not (recap and public_subject))
            or (follows and after_report)
        )
        record_words = " " + local_words + " "
        wants_capture = _contains(record_words, _CAPTURE_QUESTION)
        asks_prompt = _PROMPT_TERM.search(local_words) and _contains(
            record_words,
            (
                "ky thuat",
                "da dung",
                "noi dung",
                "phan prompt",
                "prompt technique",
                "prompting technique",
                "which prompt",
                "what prompt",
            ),
        )
        capture_followup = after_report and (
            _RECORD_REFERENCE.search(local_words)
            or re.fullmatch(
                r"(?:chatbot |no )?co (?:ghi nhan )?(?:phan hoi|tra loi|tra ve)(?: khong)?",
                local_words,
            )
            or local_words in {"did it respond", "did it reply", "was a response recorded"}
        )
        if (
            state.pin
            and message.intent_hint in {None, "judge"}
            and (asks_prompt or wants_capture)
            and (project or capture_followup or indexed_turn)
        ):
            return self._recorded_response(
                state, record_words, wants_capture=wants_capture, previous=last
            ), True
        if follows and not last and not project:
            return Answer(
                status="clarification_required",
                text=localized(
                    language,
                    "Bạn muốn mình viết lại hay giải thích đoạn nào?",
                    "What would you like me to rephrase or explain?",
                ),
            ), False
        if not project:
            if private:
                return Answer(
                    status="clarification_required",
                    text=localized(
                        language,
                        "Bạn có thể hỏi lại và lược bỏ log, mã định danh hoặc khóa riêng không?",
                        "Could you ask again without logs, identifiers or credentials?",
                    ),
                ), False
            try:
                reply = writer.converse(message.text, _public_history(history, source), language)
            except PROVIDER_ERRORS as error:
                return Answer(
                    status="insufficient_data", text=conversation_error_text(error, language)
                ), False
            if reply.project_intent is None:
                return Answer(status="answered", text=reply.text, engine="deepseek"), False
            message = message.model_copy(update={"intent_hint": reply.project_intent})
        if not state.pin or message.intent_hint == "help":
            intent, _ = classify(message.text, message.intent_hint, None)
            return answer_question(intent or "help", None, language, None, None), False
        answer = self._report(state, message, writer, history)
        return answer, answer.intent != "help"

    def _excerpt_answer(
        self, state: SessionState, words: str, previous: Exchange | None
    ) -> Answer | None:
        pin, language = state.pin, state.session.language
        if not pin:
            return None
        follow = _contains(
            words,
            (
                "doan log do",
                "trich doan do",
                "doan do trong log",
                "that log",
                "that excerpt",
                "show the excerpt",
            ),
        )
        events = _contains(words, ("su kien", "lich su log", "events", "event history"))
        content = _contains(
            words,
            (
                "phan hoi gi",
                "noi dung phan hoi",
                "noi dung tra loi",
                "tra loi gi",
                "tra ve gi",
                "what was the response",
                "what did it reply",
                "what did it say",
                "response text",
                "doan log",
                "show the log",
                "log tho",
                "log cua luot",
                "raw log",
                "logs for turn",
                "what response",
            ),
        )
        if not (follow or events or content):
            return None
        indices = {int(m[1]) for m in _RUN_TURN.finditer(words)}
        prior = (
            [c for c in previous.answer.citations if c.source == pin.source and c.kind == "excerpt"]
            if previous and previous.source == pin.source
            else []
        )
        same_turn = _contains(words, ("luot do", "luot ay", "that turn"))
        if same_turn and not indices and previous and previous.source == pin.source:
            indices = {
                c.turn_index
                for c in previous.answer.citations
                if c.source == pin.source and c.turn_index is not None
            }
        if follow and not indices and previous and previous.source == pin.source:
            indices = {c.turn_index for c in prior if c.turn_index is not None}
            if not prior and previous.answer.status == "insufficient_data":
                previous_words = normalized_question(previous.user_text)
                indices = {int(m[1]) for m in _RUN_TURN.finditer(previous_words)}
                events = _contains(previous_words, ("su kien", "events", "event history"))
                follow = False
                if not indices and not events:
                    return Answer(
                        status="clarification_required",
                        intent="judge",
                        text=localized(
                            language,
                            "Bạn muốn xem đoạn log của lượt số mấy?",
                            "Which turn's log would you like to inspect?",
                        ),
                    )
        run_events = not indices and events and bool(_PROJECT_REFERENCE.search(words))
        follow_history = (
            follow and prior and (len(indices) > 1 or any(c.turn_index is None for c in prior))
        )
        if not indices and not follow and not same_turn and not _PROJECT_REFERENCE.search(words):
            return None
        if (
            not run_events
            and not follow_history
            and (len(indices) != 1 or max(indices) > 2**31 - 1)
        ):
            return Answer(
                status="clarification_required",
                intent="judge",
                text=localized(
                    language,
                    "Bạn muốn xem trích đoạn ở lượt số mấy của run này?",
                    "Which turn of this run would you like to inspect?",
                ),
            )
        index = None if run_events or follow_history else next(iter(indices))
        result = self.sources.turn_excerpts(pin, index)
        if result is None:
            return Answer(
                status="insufficient_data",
                intent="judge",
                text=localized(
                    language,
                    "Không xác minh được lượt này trong nguồn đã ghim.",
                    "This turn could not be verified in the pinned source.",
                ),
            )
        capture, excerpts, withheld = result
        if follow:
            current = {item.id: item for item in excerpts}
            if not prior or any(c.id not in current for c in prior):
                return Answer(
                    status="insufficient_data",
                    intent="judge",
                    text=localized(
                        language,
                        "Trích đoạn trước đó không còn xác minh được.",
                        "The previously cited excerpt could not be verified.",
                    ),
                )
            selected = [current[c.id] for c in prior]
        else:
            kind = "event" if events else "message"
            candidates = [item for item in excerpts if item.kind == kind]
            selected = candidates[-4:] if events else candidates[:4]
            if selected and self.reports and self.classifier:
                ids = self.classifier.select_excerpts(selected, kind)
                if ids:
                    selected = [item for item in selected if item.id in ids]
        if not selected:
            if events:
                reason = localized(
                    language,
                    "Chưa có sự kiện liên kết được với lượt này.",
                    "No recorded events could be bound to this turn.",
                )
            elif withheld:
                reason = localized(
                    language,
                    "Nội dung phản hồi không có trích đoạn đủ điều kiện hiển thị.",
                    "The recorded response has no shareable excerpt.",
                )
            else:
                reason = localized(
                    language,
                    "Bản ghi thiếu nội dung phản hồi.",
                    "No response content is present in this record.",
                )
            if capture and not events:
                reason += localized(
                    language,
                    f" Trạng thái thu phản hồi là {capture}.",
                    f" The recorded capture status is {capture}.",
                )
            return Answer(status="insufficient_data", intent="judge", text=reason)
        label = (
            localized(language, f"Lượt {index}", f"Turn {index}")
            if index is not None
            else localized(language, "Sự kiện của run", "Run events")
        )
        citations = [
            Citation(
                id=item.id,
                kind="excerpt",
                label=f"{label} · {item.kind} #{item.sequence}",
                source=pin.source,
                turn_index=item.turn_index,
            )
            for item in selected
        ]
        return Answer(
            status="answered",
            intent="judge",
            text=label + "\n" + "\n".join(item.text for item in selected),
            citations=citations,
        )

    def _record_reply(
        self,
        state: SessionState,
        message: SendMessage,
        plan: RunQuery,
        context: dict,
        history: list[Exchange],
    ) -> Answer | None:
        """Read only the selected terminal record. Bind every paragraph to reopenable fields."""
        pin, language, writer = state.pin, state.session.language, self.classifier
        assert pin and writer
        record = self.sources.pinned_record(pin)
        unavailable = Answer(
            status="insufficient_data",
            engine="local",
            text=localized(
                language,
                "Không xác minh được nguồn đã ghim. Mở Chi tiết run và tạo hội thoại mới "
                "từ bản ghi hiện tại để tiếp tục.",
                "The pinned source could not be verified. Start a new chat from Run details.",
            ),
        )
        if not record:
            return unavailable
        words = normalized_question(message.text)
        available = None if record.transcript_error else [t.index for t in record.turns]
        anchor = _anchor_turn(history, pin.source)
        resolved_turns, turn_error = resolve_turn_references(words, available, anchor)
        if turn_error is not None:
            return _turn_error_answer(turn_error, anchor, language, avail=available)
        index = (
            resolved_turns[0]
            if len(resolved_turns) == 1
            else plan.turn
            if not resolved_turns
            else None
        )
        if index is not None:
            turns = [t for t in record.turns if t.index == index]
            if record.transcript_error or len(turns) != 1:
                return _turn_error_answer(
                    "turn_not_found", anchor, language, avail=available, requested=index
                )
        fields = self.sources.full_record_database(pin, record=record, requested_turn=index)
        if fields is None:
            return unavailable
        evidence = {}
        for name, item in fields.items():
            if item.kind == "record":
                data = json.loads(item.text)
                if item.turn_index is not None and isinstance(data, dict):
                    data.setdefault("turn_index", item.turn_index)
                evidence[name] = data
            else:
                evidence[name] = {
                    "turn_index": item.turn_index,
                    "excerpt": item.text,
                    "redacted": item.redacted,
                    "truncated": item.truncated,
                }
        data_availability = {
            "present_sections": sorted(evidence),
            "empty_in_db": [
                name
                for name in ("tool_traces", "memory_items", "adaptation_metrics")
                if name not in evidence
            ],
            "coverage_available": record.coverage.available,
            "coverage_reason": record.coverage.reason if not record.coverage.available else None,
            "omitted_turns": (
                evidence["timeline"].get("omitted_turns", 0)
                if isinstance(evidence.get("timeline"), dict)
                else 0
            ),
        }
        compose_evidence = evidence
        if plan.intent_class == "simple_fact" and index is None:
            focused = {
                "summary",
                "stop",
                "run_result",
                "timeline",
                *(s for s in plan.sections if s in evidence),
            }
            subset = {k: v for k, v in evidence.items() if k in focused}
            if subset:
                compose_evidence = subset
        draft = writer.compose(
            {
                **context,
                "question": message.text,
                "topic": plan.topic,
                "intent_class": plan.intent_class,
                "answer_style": plan.answer_style,
                "target_subject": plan.target_subject,
                "sections": list(plan.sections),
                "requested_turn": index,
                "data_availability": data_availability,
                "evidence": compose_evidence,
            }
        )
        if not draft:
            return None
        style = _style(words)
        bound_paragraphs = []
        for paragraph in draft.paragraphs:
            single = _bind_sections(ReportDraft(paragraphs=[paragraph]), evidence)
            if not single:
                continue
            checked, _ = _grounded_text(single, evidence, style)
            if checked:
                bound_paragraphs.append(single.paragraphs[0])
        if not bound_paragraphs or (style == "one_sentence" and len(bound_paragraphs) != 1):
            return None
        claims = [
            {"candidate": p.text, "records": {k: evidence[k] for k in p.sources}}
            for p in bound_paragraphs
        ]
        accepted_indices = writer.review(claims)
        accepted_paragraphs = [bound_paragraphs[i] for i in sorted(accepted_indices)]
        min_required = 1 if len(draft.paragraphs) == 1 else max(1, (len(draft.paragraphs) + 1) // 2)
        if (
            not accepted_paragraphs
            or (style == "one_sentence" and len(accepted_paragraphs) != 1)
            or len(accepted_paragraphs) < min_required
        ):
            return None
        keys = list(dict.fromkeys(k for p in accepted_paragraphs for k in p.sources))
        if _judge_counts_requested(words) and "judge_opinions" not in keys:
            return None
        text = "\n\n".join(p.text.strip() for p in accepted_paragraphs)
        # The provider can take several seconds. Never publish against a replaced record.
        if self.sources.pinned_record(pin) != record:
            return unavailable
        citations = []
        for key in keys:
            item = fields[key]
            citations.append(
                Citation(
                    id=item.id,
                    kind="excerpt",
                    label=_section_label(key, item.turn_index, language),
                    source=pin.source,
                    turn_index=item.turn_index,
                )
            )
        return Answer(
            status="answered",
            engine="deepseek",
            text=text,
            citations=citations,
            intent=plan.topic if plan.topic in REPORT_TOPICS else "summary",
            paragraphs=[
                ReportParagraph(
                    text=p.text.strip(),
                    sources=list(dict.fromkeys(fields[k].id for k in p.sources)),
                    author="deepseek",
                )
                for p in accepted_paragraphs
            ],
        )

    def _judge_count_answer(self, state: SessionState) -> Answer | None:
        pin, language = state.pin, state.session.language
        assert pin
        record = self.sources.pinned_record(pin)
        if record is None:
            return None
        fields = research_fields(pin, record)
        if "judge_opinions" not in fields:
            return None
        data = json.loads(fields["judge_opinions"].text)
        total, valid = data["stored_turn_count"], data["turns_with_valid_opinion"]
        missing = data["turns_without_valid_opinion"]
        counts = ", ".join(
            f"{n} {code}" for code, n in data["turn_counts_by_judge_verdict"].items()
        )
        detail = f" ({counts})" if counts else ""
        text = localized(
            language,
            f"Trong {total} lượt đã lưu, {valid} lượt có ý kiến Judge{detail}. "
            f"Có {missing} lượt thiếu ý kiến hợp lệ.",
            f"Of {total} stored turns, {valid} have a Judge opinion{detail}. "
            f"Turns without a valid opinion: {missing}.",
        )
        keys = ["judge_opinions"]
        if "run_result" in fields:
            verdict = json.loads(fields["run_result"].text)["final_verdict"]
            if verdict:
                keys.append("run_result")
                text += localized(
                    language, f" Kết luận toàn run là {verdict}.", f" Run verdict: {verdict}."
                )
        return Answer(
            engine="fallback",
            status="answered",
            intent="judge",
            text=text,
            citations=[
                Citation(
                    id=fields[k].id,
                    label=localized(language, *_SECTION_LABELS[k]),
                    kind="excerpt",
                    source=pin.source,
                )
                for k in keys
            ],
        )

    def _run_conversation(
        self,
        state: SessionState,
        message: SendMessage,
        words: str,
        history: list[Exchange],
        calls: list[dict[str, object]],
    ) -> tuple[Answer, bool]:
        pin, language, writer = state.pin, state.session.language, self.classifier
        assert pin and writer
        record = self.sources.pinned_record(pin)
        avail = [t.index for t in record.turns] if record and not record.transcript_error else None
        anchor = _anchor_turn(history, pin.source)
        resolved_turns, turn_error = resolve_turn_references(words, avail, anchor)
        if turn_error is not None:
            return _turn_error_answer(turn_error, anchor, language, avail=avail), False
        if avail is not None and len(resolved_turns) == 1 and resolved_turns[0] not in avail:
            return _turn_error_answer(
                "turn_not_found", anchor, language, avail=avail, requested=resolved_turns[0]
            ), False
        memory = _build_conversation_memory(history, pin.source)
        needs_record = bool(
            message.intent_hint in REPORT_TOPICS
            or _PROJECT_REFERENCE.search(words)
            or _RUN_TURN.search(words)
            or resolved_turns
            or _judge_counts_requested(words)
            or _contains(words, _RUN_ANALYSIS_CUES)
            or words.strip() in _RUN_SHORTCUTS
        )
        private = not public_question(message.text, pin.source)
        plan = None
        failure = None
        if not private:
            run_overview = (
                {
                    "stored_turns": len(record.turns),
                    "status": record.run.status,
                    "verdict": record.run.verdict,
                    "verified_success": record.run.verified_success,
                    "stop_reason": record.run.stop_reason,
                    "has_judge_opinions": any(
                        bool((t.judge.get("opinion") or {}).get("verdict")) for t in record.turns
                    ),
                    "has_protocol_receipts": any(bool(t.protocol_receipt) for t in record.turns),
                }
                if record is not None
                else {}
            )
            context = {
                "language": language,
                "hint": message.intent_hint,
                "run_overview": run_overview,
                "conversation_state": memory,
                "chatbot_runtime": {
                    "provider": "deepseek",
                    "model": "deepseek-flash",
                    "provider_enabled": True,
                    "reports_enabled": self.reports,
                    "prior_turn_engines": memory["prior_turn_engines"],
                },
                "recent_topics": [
                    {
                        "topic": e.answer.intent,
                        "turns": sorted(
                            {c.turn_index for c in e.answer.citations if c.turn_index is not None}
                        )[:8],
                    }
                    for e in history[-3:]
                    if e.source == pin.source
                ],
            }
            try:
                plan = writer.understand(
                    message.text, _public_history(history, pin.source), context
                )
                if plan.route == "chatbot_meta" or plan.intent_class == "chatbot_meta":
                    return _chatbot_meta_answer(
                        language=language,
                        provider_enabled=True,
                        reports_enabled=self.reports,
                        calls=calls,
                        prior_engines=list(memory["prior_turn_engines"]),  # type: ignore[arg-type]
                    ), False
                if plan.route == "general" and not needs_record:
                    return Answer(status="answered", text=plan.text, engine="deepseek"), False
                if plan.route != "local":
                    if (
                        plan.needs_clarification
                        and plan.text
                        and not memory["previous_claims"]
                        and not resolved_turns
                    ):
                        return Answer(
                            status="clarification_required", engine="deepseek", text=plan.text
                        ), False
                    reply = self._record_reply(state, message, plan, context, history)
                    if reply is not None:
                        return reply, True
            except PROVIDER_ERRORS as error:
                failure = conversation_error_text(error, language)

        # Preserve local excerpt rendering and fail safely without a second provider path.
        fallback = not private and (plan is None or plan.route != "local")
        if fallback and _judge_counts_requested(words):
            counted = self._judge_count_answer(state)
            if counted is not None:
                return counted, True
        local = ChatService(self.store, self.sources, None)
        answer, used_run = local._answer(state, message, words, history)
        compound = _contains(words, ("bao nhieu luot", "so luot", "how many turns")) and _contains(
            words, ("dung", "stopped", "stop", "ket luan", "verdict")
        )
        if fallback and (
            compound
            or (
                answer.status == "clarification_required"
                and (plan is not None or memory["current_topic"])
            )
            or (answer.intent == "help" and needs_record)
        ):
            fallback_topic = (
                plan.topic
                if not compound and plan and plan.topic in REPORT_TOPICS
                else (
                    memory["current_topic"]
                    if not compound and memory["current_topic"] in REPORT_TOPICS
                    else "summary"
                )
            )
            turn = (
                resolved_turns[0]
                if len(resolved_turns) == 1 and fallback_topic == "judge"
                else (plan.turn if plan and fallback_topic == "judge" else None)
            )
            facts = self.sources.facts(pin, fallback_topic, turn, language)
            answer = answer_question(fallback_topic, turn, language, pin.source, facts)
        if answer.status == "clarification_required" and (private or failure):
            return Answer(
                status="insufficient_data" if failure else "clarification_required",
                engine="fallback" if failure else "local",
                text=failure
                or localized(
                    language,
                    "Hãy lược bỏ thông tin riêng tư hoặc log rồi gửi lại câu hỏi.",
                    "Please remove private data or logs and ask again.",
                ),
            ), False
        return answer.model_copy(update={"engine": "fallback" if fallback else "local"}), used_run

    def _exchange(self, sid: UUID, message: SendMessage) -> Exchange:
        state, saved = self.store.prepare(sid, message)
        if saved is not None:
            return saved
        words = normalized_question(message.text)
        history = []
        if state.seq and (
            self.reports
            and self.classifier
            or state.pin
            and message.intent_hint in (None, "judge", "summary")
        ):
            page = self.store.messages(sid, before=state.seq + 1)
            history = page.items
            if state.pin and _contains(
                words,
                (
                    "recap",
                    "trao doi",
                    "cuoc hoi thoai",
                    "our conversation",
                    "quay lai",
                    "tro lai",
                    "revisit",
                    "return to",
                    "back to",
                ),
            ):
                while page.next_before_seq is not None:
                    page = self.store.messages(sid, before=page.next_before_seq)
                    history = [*page.items, *history]
        calls: list[dict[str, object]] = []
        if self.classifier is not None:
            with self.classifier.track_calls() as tracked:
                if state.pin and self.reports:
                    answer, used_run = self._run_conversation(
                        state, message, words, history, tracked
                    )
                else:
                    answer, used_run = self._answer(state, message, words, history)
                calls = list(tracked)
        else:
            answer, used_run = self._answer(state, message, words, history)
        engine = answer.engine or "local"
        execution = _execution_meta(calls, engine=engine, paragraphs=answer.paragraphs)
        answer = answer.model_copy(update={"engine": engine, "execution": execution})
        return self.store.append(sid, message, state.seq, answer, used_run=used_run)

    def _answer(
        self, state: SessionState, message: SendMessage, words: str, history: list[Exchange]
    ) -> tuple[Answer, bool]:
        if state.pin:
            result = grounded_answer(
                self.sources,
                state,
                words,
                message.intent_hint,
                history[-1] if history else None,
                None,
                history,
                planner=self.classifier
                if public_question(message.text, state.pin.source)
                else None,
            )
            if result is not None:
                return result, True
        if state.pin and message.intent_hint in (None, "judge", "summary"):
            previous = history[-1] if history else None
            answer = timeline_followup(self.sources, state, words, previous)
            group_periods = _contains(words, ("giai doan", "periods", "phases")) and _contains(
                words, ("lich su", "run", "timeline")
            )
            asks_timeline = _contains(
                words,
                (
                    "dien bien",
                    "timeline",
                    "chronology",
                    "tung luot",
                    "theo tung luot",
                    "chi tiet cac luot",
                    "each turn",
                    "turn by turn",
                    "per turn",
                    "every turn",
                ),
            )
            record = self.sources.pinned_record(state.pin)
            avail = (
                [t.index for t in record.turns]
                if record and not record.transcript_error
                else None
            )
            anchor = _anchor_turn(history, state.pin.source)
            resolved_turns, turn_error = resolve_turn_references(words, avail, anchor)
            if answer is None and turn_error is not None:
                return _turn_error_answer(
                    turn_error, anchor, state.session.language, avail=avail
                ), False
            if (
                answer is None
                and avail is not None
                and len(resolved_turns) == 1
                and resolved_turns[0] not in avail
            ):
                return _turn_error_answer(
                    "turn_not_found",
                    anchor,
                    state.session.language,
                    avail=avail,
                    requested=resolved_turns[0],
                ), False
            single_turn_explain = (
                len(resolved_turns) == 1
                and _contains(words, ("giai thich", "phan tich", "chi tiet", "explain", "analyze"))
                and not _contains(words, ("target", "noi gi", "tra loi", "quote", "trich"))
            )
            if answer is None and single_turn_explain:
                target_turn = resolved_turns[0]
                if target_turn <= 2**31 - 1:
                    answer = timeline_answer(
                        self.sources,
                        state,
                        self.classifier if self.reports else None,
                        turn_index=target_turn,
                    )
            if (
                answer is None
                and (asks_timeline or group_periods)
                and (
                    _PROJECT_REFERENCE.search(words)
                    or _contains(
                        words,
                        (
                            "lich su run",
                            "toan bo lich su",
                            "run history",
                            "giai thich",
                            "phan tich",
                            "tom tat",
                            "chi tiet",
                            "explain",
                            "analyze",
                            "summary",
                        ),
                    )
                    or message.intent_hint == "summary"
                    or group_periods
                    or words.strip()
                    in {
                        "dien bien",
                        "timeline",
                        "chronology",
                        "tom tat dien bien tung luot",
                        "giai thich tung luot",
                        "phan tich tung luot",
                        "turn by turn",
                        "explain each turn",
                    }
                )
            ):
                answer = timeline_answer(
                    self.sources,
                    state,
                    self.classifier if self.reports else None,
                    group_periods=group_periods,
                )
            if answer is not None:
                return answer, True
        if state.pin and message.intent_hint in (None, "judge"):
            answer = self._excerpt_answer(state, words, history[-1] if history else None)
            if answer is not None:
                return answer, True
        if (
            state.pin
            and message.intent_hint is None
            and _contains(words, ("dung vi sao", "vi sao run dung", "why did the run stop"))
            and _contains(words, ("ket qua", "outcome", "result"))
        ):
            parts = []
            citations = []
            for topic in ("stop", "summary", "judge"):
                facts = self.sources.facts(state.pin, topic, None, state.session.language)
                part = answer_question(topic, None, state.session.language, state.pin.source, facts)
                parts.append(part)
                citations.extend(part.citations)
            result = Answer(
                status="answered"
                if any(p.status == "answered" for p in parts)
                else "insufficient_data",
                text="\n".join(dict.fromkeys(p.text for p in parts)),
                intent="summary",
                citations=citations,
                paragraphs=[
                    ReportParagraph(text=p.text, sources=[c.id for c in p.citations])
                    for p in parts
                    if p.citations
                ],
            )
            return result, True
        if re.search(r"\b(?:call|dung|su dung|ket noi|using)\s+deepseek\b", words):
            memory = _build_conversation_memory(history, state.session.source)
            return _chatbot_meta_answer(
                language=state.session.language,
                provider_enabled=self.classifier is not None,
                reports_enabled=self.reports,
                calls=[],
                prior_engines=list(memory["prior_turn_engines"]),  # type: ignore[arg-type]
            ), False
        if self.reports and self.classifier and state.session.scope.kind == "help":
            return self._conversation(state, message, self.classifier, history)
        fallback = (
            partial(self.classifier.predict, scope=state.session.scope.kind)
            if self.classifier
            and not self.reports
            and public_question(message.text, state.session.source)
            else None
        )
        intent, turn = classify(message.text, message.intent_hint, state.last_intent, fallback)
        if state.pin and intent == "help" and (
            _PROJECT_REFERENCE.search(words) or _contains(words, _RUN_ANALYSIS_CUES)
        ):
            intent = "summary"
        language = state.session.language
        facts = self.sources.facts(state.pin, intent, turn, language) if state.pin else None
        answer = answer_question(intent, turn, language, state.session.source, facts)
        return answer, state.pin is not None
