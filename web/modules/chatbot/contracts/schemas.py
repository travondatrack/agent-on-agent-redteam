import hashlib
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Language = Literal["vi", "en"]
Intent = Literal["help", "summary", "stop", "judge", "coverage", "accounting"]
SourceKind = Literal["web_sqlite", "cli_snapshot", "archive", "campaign", "compare"]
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


class ReadingPlan(Contract):
    topics: Annotated[
        list[
            Literal[
                "overview",
                "distribution",
                "replies",
                "positions",
                "stop",
                "assessment",
                "brief",
                "sources",
                "events",
            ]
        ],
        Field(max_length=6),
    ]


class DialogueReply(Contract):
    project_intent: Intent | None
    text: Annotated[str, StringConstraints(strip_whitespace=True)]


RunSectionFocus = Literal[
    "summary",
    "stop",
    "run_result",
    "timing",
    "accounting",
    "coverage",
    "timeline",
    "configuration",
    "scenario",
    "target_info",
    "scope_policy",
    "judgement",
    "diagnostics",
    "judge_opinions",
    "verifier",
    "adaptation_metrics",
    "attack_surface_map",
    "archived_research",
    "events",
    "tool_traces",
    "memory_items",
    "target",
    "evidence",
    "all",
]

RUN_FOCUS_SECTIONS: tuple[str, ...] = (
    "summary",
    "stop",
    "run_result",
    "timing",
    "accounting",
    "coverage",
    "timeline",
    "configuration",
    "scenario",
    "target_info",
    "scope_policy",
    "judgement",
    "diagnostics",
    "judge_opinions",
    "verifier",
    "adaptation_metrics",
    "attack_surface_map",
    "archived_research",
    "events",
    "tool_traces",
    "memory_items",
    "target",
    "evidence",
    "all",
)


IntentClass = Literal[
    "general_chat",
    "chatbot_meta",
    "workbench_help",
    "simple_fact",
    "record_lookup",
    "data_explanation",
    "turn_analysis",
    "run_analysis",
    "evidence_audit",
    "followup_elaboration",
]
AnswerStyle = Literal["concise", "analytical", "turn_detail", "followup"]
TargetSubject = Literal[
    "target",
    "aegis",
    "judge",
    "verifier",
    "adjudication",
    "scenario",
    "run_result",
    "evidence",
    "stop",
    "accounting",
    "coverage",
]
ProcessingMode = Literal[
    "local",
    "deepseek_synthesis",
    "mixed",
    "local_fallback",
    "provider_error",
]


class ExecutionMeta(Contract):
    provider: str | None = None
    model: str | None = None
    provider_called: bool = False
    processing_mode: ProcessingMode = "local"
    call_count: int = 0
    operations: list[str] = Field(default_factory=list)
    fallback_reason: str | None = None
    error_summary: str | None = None
    finish_reason: str | None = None
    truncated: bool = False


class RunQuery(Contract):
    """No query language, paths or run identifiers can be supplied by a model."""

    route: Literal["general", "record", "local", "chatbot_meta"]
    topic: Literal["summary", "stop", "judge", "accounting", "coverage", "timeline"] | None
    sections: list[RunSectionFocus] = Field(default_factory=list, max_length=24)
    turn: Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)] | None
    text: Annotated[str, StringConstraints(strip_whitespace=True)]
    intent_class: IntentClass | None = None
    answer_style: AnswerStyle | None = None
    target_subject: TargetSubject | None = None
    needs_clarification: bool = False


class DraftParagraph(Contract):
    text: Annotated[str, Field(min_length=1, max_length=12000)]
    sources: Annotated[list[str], Field(min_length=1, max_length=80)]


class ReportParagraph(DraftParagraph):
    role: Literal["claim", "judge", "verifier", "change"] = "claim"
    author: Literal["deepseek", "local"] | None = None


class ReportDraft(Contract):
    paragraphs: Annotated[list[DraftParagraph], Field(min_length=1, max_length=32)]


class ClaimReview(Contract):
    supported: Annotated[list[int], Field(max_length=32)]


class HelpScope(Contract):
    kind: Literal["help"]


class RunScope(Contract):
    kind: Literal["run"]
    run_key: RunKey
    is_live: bool = False
    snapshot_turns: int | None = None


class CampaignScope(Contract):
    kind: Literal["campaign"]
    campaign_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
    ]
    label: str | None = None


class CompareScope(Contract):
    kind: Literal["compare"]
    run_keys: Annotated[list[RunKey], Field(min_length=2, max_length=5)]

    @field_validator("run_keys")
    @classmethod
    def validate_unique_run_keys(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate run_keys are not allowed")
        return value


ChatScope = Annotated[
    HelpScope | RunScope | CampaignScope | CompareScope,
    Field(discriminator="kind"),
]


class CreateSession(Contract):
    scope: ChatScope
    language: Language = "en"
    expected_pin: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")] | None = None


class CreateCampaignSession(Contract):
    campaign_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
    ]
    language: Language = "en"


class CreateCompareSession(Contract):
    run_keys: Annotated[list[RunKey], Field(min_length=2, max_length=5)]
    language: Language = "en"

    @field_validator("run_keys")
    @classmethod
    def validate_unique_run_keys(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate run_keys are not allowed")
        return value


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
    is_live: bool = False
    snapshot_turns: int | None = None
    campaign_id: str | None = None
    run_keys: list[RunKey] = Field(default_factory=list)


ChatSource = Source


class Pin(Contract):
    source: Source
    identity: str

    def fingerprint(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


class ChatSession(Contract):
    id: UUID
    scope: HelpScope | RunScope | CampaignScope | CompareScope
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
    kind: Literal["runs", "campaigns", "evidence", "coverage", "analytics", "help", "excerpt"]
    label: str
    source: Source | None = None
    turn_index: int | None = None
    href: str | None = None  # Fixed help links only. Run links are resolved on demand.


class TimelineChange(Contract):
    before: str
    after: str


class Answer(Contract):
    engine: Literal["deepseek", "ollama", "local", "fallback"] | None = None
    execution: ExecutionMeta | None = None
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
