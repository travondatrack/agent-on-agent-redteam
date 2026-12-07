from functools import partial
from threading import Condition
from uuid import UUID

from web.chat_context import Fact, RunSources
from web.chat_contracts import Answer, Citation, Exchange, Intent, Language, SendMessage, Source
from web.chat_knowledge import HELP, DeepSeekClassifier, classify, localized
from web.chat_store import ChatStore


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


class ChatService:
    def __init__(
        self, store: ChatStore, sources: RunSources, classifier: DeepSeekClassifier | None
    ) -> None:
        self.store = store
        self.sources = sources
        self.classifier = classifier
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

    def _exchange(self, sid: UUID, message: SendMessage) -> Exchange:
        state, saved = self.store.prepare(sid, message)
        if saved is not None:
            return saved
        fallback = (
            partial(self.classifier.predict, scope=state.session.scope.kind)
            if self.classifier
            else None
        )
        intent, turn = classify(message.text, message.intent_hint, state.last_intent, fallback)
        language = state.session.language
        facts = self.sources.facts(state.pin, intent, turn, language) if state.pin else None
        answer = answer_question(intent, turn, language, state.session.source, facts)
        return self.store.append(sid, message, state.seq, answer)
