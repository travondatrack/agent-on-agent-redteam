import re
import unicodedata
from functools import partial
from threading import Condition
from uuid import UUID

from app.model_clients.base import ModelMessage
from web.chat_claims import grounded_answer
from web.chat_context import Fact, RunSources
from web.chat_contracts import (
    Answer,
    Citation,
    Exchange,
    Intent,
    Language,
    ReportDraft,
    ReportParagraph,
    SendMessage,
    Source,
)
from web.chat_knowledge import (
    HELP,
    KEYWORDS,
    PROVIDER_ERRORS,
    STOP_GLOSS,
    DeepSeekClassifier,
    classify,
    conversation_error_text,
    localized,
    normalized_question,
)
from web.chat_privacy import private_text
from web.chat_store import ChatStore, SessionState
from web.chat_timeline import timeline_answer, timeline_followup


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
    return set(re.findall(r"\d+(?:\.\d+)?|\b[A-Z][A-Z0-9]+_[A-Z0-9_]+\b", text.replace(",", ".")))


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
            or private_text(item.user_text, source)
            or private_text(item.answer.text, source)
        ):
            break
        history.append(
            (ModelMessage("user", item.user_text), ModelMessage("assistant", item.answer.text))
        )
    return [message for pair in reversed(history) for message in pair]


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

        private = private_text(message.text, source)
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
                return Answer(status="answered", text=reply.text), False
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
            history = self.store.messages(sid, before=state.seq + 1).items
        if state.pin:
            writer = (
                self.classifier
                if self.reports and not private_text(message.text, state.pin.source)
                else None
            )
            result = grounded_answer(
                self.sources,
                state,
                words,
                message.intent_hint,
                history[-1] if history else None,
                writer,
                history,
            )
            if result is not None:
                return self.store.append(sid, message, state.seq, result)
        if state.pin and message.intent_hint in (None, "judge", "summary"):
            previous = history[-1] if history else None
            answer = timeline_followup(self.sources, state, words, previous)
            group_periods = _contains(words, ("giai doan", "periods", "phases")) and _contains(
                words, ("lich su", "run", "timeline")
            )
            asks_timeline = _contains(words, ("dien bien", "timeline", "chronology"))
            if (
                answer is None
                and (asks_timeline or group_periods)
                and (
                    _PROJECT_REFERENCE.search(words)
                    or _contains(words, ("lich su run", "toan bo lich su", "run history"))
                    or message.intent_hint == "summary"
                    or group_periods
                    or words.strip()
                    in {"dien bien", "timeline", "chronology", "tom tat dien bien tung luot"}
                )
            ):
                answer = timeline_answer(
                    self.sources, state, self.classifier if self.reports else None,
                    group_periods=group_periods,
                )
            if answer is not None:
                return self.store.append(sid, message, state.seq, answer)
        if state.pin and message.intent_hint in (None, "judge"):
            answer = self._excerpt_answer(state, words, history[-1] if history else None)
            if answer is not None:
                return self.store.append(sid, message, state.seq, answer)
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
            return self.store.append(sid, message, state.seq, result)
        if self.reports and self.classifier:
            answer, used_run = self._conversation(state, message, self.classifier, history)
            return self.store.append(sid, message, state.seq, answer, used_run=used_run)
        fallback = (
            partial(self.classifier.predict, scope=state.session.scope.kind)
            if self.classifier
            and not self.reports
            and not private_text(message.text, state.session.source)
            else None
        )
        intent, turn = classify(message.text, message.intent_hint, state.last_intent, fallback)
        language = state.session.language
        facts = self.sources.facts(state.pin, intent, turn, language) if state.pin else None
        answer = answer_question(intent, turn, language, state.session.source, facts)
        return self.store.append(sid, message, state.seq, answer)
