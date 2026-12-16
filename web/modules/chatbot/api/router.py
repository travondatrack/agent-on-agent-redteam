import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.model_clients.base import ModelClient
from web.contracts import ArchiveArtifact, RunDetail
from web.modules.chatbot.contracts.schemas import (
    ChatError,
    ChatSession,
    CreateSession,
    EvidenceExcerpt,
    Exchange,
    MessagesPage,
    RenameSession,
    RunScope,
    SendMessage,
    SessionsPage,
)
from web.modules.chatbot.persistence.store import ChatStore
from web.modules.chatbot.providers.deepseek import DeepSeekClassifier
from web.modules.chatbot.retrieval.sources import RunSources
from web.modules.chatbot.services.orchestrator import ChatService
from web.modules.chatbot.settings.config import (
    chat_enabled,
    deepseek_enabled,
    reports_enabled,
)


class ChatJSONResponse(JSONResponse):
    # Windows PowerShell 5.1 uses a legacy encoding when the response omits a charset.
    media_type = "application/json; charset=utf-8"


@dataclass(frozen=True, kw_only=True)
class ChatMountContext:
    app: FastAPI
    state_dir: Path
    local_non_demo: bool
    authorize: Callable[[Request], None]
    read_web_run: Callable[[str], RunDetail | None]
    read_history_run: Callable[[str], RunDetail]
    cli_database: Path | None
    cli_snapshot_version: Callable[[], tuple[int, int] | None]
    archive_root: Path
    archive_artifacts: Mapping[str, ArchiveArtifact]
    create_deepseek_client: Callable[[], ModelClient] | None = None


def mount_chat(context: ChatMountContext) -> None:
    if not context.local_non_demo or not chat_enabled():
        return
    try:
        chat = FastAPI(
            openapi_url=None, docs_url=None, redoc_url=None, default_response_class=ChatJSONResponse
        )
        store = ChatStore(context.state_dir)
        sources = RunSources(context)
        classifier = (
            DeepSeekClassifier(context.create_deepseek_client)
            if deepseek_enabled() and context.create_deepseek_client is not None
            else None
        )
        service = ChatService(store, sources, classifier, reports=reports_enabled())
    except Exception:  # Isolate Workbench startup from optional Chatbot initialization errors.
        logging.getLogger("uvicorn.error").exception("Failed to initialize Chatbot module")
        return

    def require_operator(request: Request) -> None:
        context.authorize(request)

    secured = APIRouter(dependencies=[Depends(require_operator)])

    @chat.exception_handler(ChatError)
    async def chat_error(_: Request, exc: ChatError) -> JSONResponse:
        return ChatJSONResponse({"detail": exc.detail, "code": exc.code}, status_code=exc.status)

    @chat.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        return ChatJSONResponse(
            {"detail": "Invalid chat request.", "code": "invalid_request"}, status_code=422
        )

    @chat.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        code = {401: "invalid_token", 403: "operator_required", 422: "invalid_request"}.get(
            exc.status_code, "http_error"
        )
        return ChatJSONResponse(
            {"detail": exc.detail, "code": code}, status_code=exc.status_code, headers=exc.headers
        )

    @chat.get("/status")
    def status() -> dict[str, bool]:
        return {"enabled": True}

    @secured.post("/sessions", status_code=201)
    def create(payload: CreateSession) -> ChatSession:
        pin = None
        if isinstance(payload.scope, RunScope):
            pin, run = sources.resolve(payload.scope.run_key)
            if payload.expected_pin and pin.fingerprint() != payload.expected_pin:
                raise ChatError(
                    409, "source_changed", "Nguồn run đã thay đổi. Hãy mở lại chi tiết run."
                )
            if run.run.terminal is not True:
                raise ChatError(409, "run_not_terminal", "Select a confirmed terminal run.")
            return store.create(payload, pin, run.run.title)
        return store.create(payload, pin)

    @secured.get("/capabilities")
    def capabilities() -> dict[str, bool]:
        return {"provider": classifier is not None, "reports": bool(classifier and service.reports)}

    @secured.get("/sessions")
    def sessions() -> SessionsPage:
        return store.list_sessions()

    @secured.get("/sessions/page/{cursor}")
    def sessions_after(cursor: str) -> SessionsPage:
        return store.list_sessions(cursor)

    @secured.put("/sessions/{sid}")
    def rename(sid: UUID, payload: RenameSession) -> ChatSession:
        return store.rename(sid, payload.title)

    @secured.delete("/sessions/{sid}", status_code=204)
    def delete(sid: UUID) -> Response:
        store.delete(sid)
        return Response(status_code=204)

    @secured.get("/sessions/{sid}/messages")
    def messages(sid: UUID) -> MessagesPage:
        return store.messages(sid)

    @secured.get("/sessions/{sid}/messages/before/{seq}")
    def messages_before(
        sid: UUID, seq: Annotated[int, PathParam(ge=1, le=2**63 - 1)]
    ) -> MessagesPage:
        return store.messages(sid, seq)

    @secured.post("/sessions/{sid}/messages")
    def send(sid: UUID, payload: SendMessage) -> Exchange:
        return service.send(sid, payload)

    @secured.get("/sessions/{sid}/messages/{seq}/excerpts/{eid}")
    def excerpt(
        sid: UUID,
        seq: Annotated[int, PathParam(ge=1, le=100)],
        eid: Annotated[str, PathParam(pattern=r"^[a-f0-9]{64}$")],
        response: Response,
    ) -> EvidenceExcerpt:
        state = store.get(sid)
        items = store.messages(sid, before=seq + 1).items
        if state.pin and items and items[-1].seq == seq:
            for c in items[-1].answer.citations:
                if c.kind == "excerpt" and c.id == eid and c.source == state.pin.source:
                    item = sources.find_excerpt(state.pin, c.turn_index, eid)
                    if item is not None:
                        response.headers["Cache-Control"] = "no-store"
                        return item
        raise ChatError(404, "excerpt_unavailable", "The cited excerpt is unavailable.")

    @secured.get("/sessions/{sid}/source-links")
    def source_links(sid: UUID) -> dict[str, str]:
        return sources.links(store.get(sid).pin)

    chat.include_router(secured)
    context.app.mount("/api/workbench/chat", chat)
