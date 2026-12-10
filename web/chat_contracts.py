import hashlib
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Language = Literal["vi", "en"]
Intent = Literal["help", "summary", "stop", "judge", "coverage", "accounting"]
SourceKind = Literal["web_sqlite", "cli_snapshot", "archive"]
RunKey = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]


class ChatError(Exception):
    def __init__(self, status: int, code: str, detail: str):
        self.status = status
        self.code = code
        self.detail = detail
        super().__init__(detail)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IntentPrediction(Contract):
    intent: Intent | None
    turn_index: Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)] | None


class DialogueReply(Contract):
    project_intent: Intent | None
    text: Annotated[str, StringConstraints(strip_whitespace=True, max_length=5000)]


class DraftParagraph(Contract):
    text: Annotated[str, Field(min_length=1, max_length=1500)]
    sources: Annotated[list[str], Field(min_length=1, max_length=12)]


class ReportParagraph(DraftParagraph):
    role: Literal["claim", "judge", "verifier", "change"] = "claim"
    author: Literal["deepseek", "local"] | None = None


class ReportDraft(Contract):
    paragraphs: Annotated[list[DraftParagraph], Field(min_length=1, max_length=12)]


class ClaimReview(Contract):
    supported: Annotated[list[int], Field(max_length=12)]


class HelpScope(Contract):
    kind: Literal["help"]


class RunScope(Contract):
    kind: Literal["run"]
    run_key: RunKey


class CreateSession(Contract):
    scope: Annotated[HelpScope | RunScope, Field(discriminator="kind")]
    language: Language = "vi"
    expected_pin: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")] | None = None


class RenameSession(Contract):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class SendMessage(Contract):
    request_id: UUID
    text: str
    intent_hint: Intent | None = None

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not 1 <= len(value.strip()) <= 2000:
            raise ValueError("Invalid message length")
        return value


class Source(Contract):
    kind: SourceKind
    label: str
    run_key: RunKey
    run_id: str


class Pin(Contract):
    source: Source
    identity: str

    def fingerprint(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


class ChatSession(Contract):
    id: UUID
    scope: HelpScope | RunScope
    title: str
    language: Language
    source: Source | None
    source_pin: str | None = None
    created_at: str
    updated_at: str


class EvidenceExcerpt(Contract):
    id: str
    kind: Literal["message", "event", "record"]
    sequence: int
    turn_index: int | None
    text: str
    redacted: bool = False
    truncated: bool = False


class EvidenceSelection(Contract):
    refs: Annotated[list[str], Field(min_length=1, max_length=4)]


class Citation(Contract):
    id: str
    kind: Literal["runs", "evidence", "coverage", "analytics", "help", "excerpt"]
    label: str
    source: Source | None = None
    turn_index: int | None = None
    href: str | None = None  # Fixed help links only. Run links are resolved on demand.


class TimelineChange(Contract):
    before: str
    after: str


class Answer(Contract):
    status: Literal["answered", "clarification_required", "insufficient_data"]
    text: str
    intent: Intent | None = None
    citations: list[Citation] = Field(default_factory=list)
    timeline_changes: list[TimelineChange] = Field(default_factory=list)
    paragraphs: list[ReportParagraph] = Field(default_factory=list)
    presentation: Literal["prose", "timeline", "comparison", "sources"] | None = None
    subject: Literal["stop", "target", "changes", "summary", "assessment", "compound"] | None = None


class Exchange(Contract):
    seq: int
    request_id: UUID
    created_at: str
    user_text: str
    source: Source | None
    answer: Answer


class SessionsPage(Contract):
    items: list[ChatSession]
    next_cursor: str | None


class MessagesPage(Contract):
    session: ChatSession
    items: list[Exchange]
    next_before_seq: int | None
