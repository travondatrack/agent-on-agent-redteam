import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.model_clients.base import ModelClient
from web.contracts import ArchiveArtifact, RunDetail
from web.modules.chatbot.contracts.schemas import (
    CampaignScope,
    ChatError,
    ChatSession,
    CompareScope,
    CreateCampaignSession,
    CreateCompareSession,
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
    ChatbotSettingsData,
    ChatbotSettingsRead,
    ChatbotSettingsStore,
    chat_enabled,
    reports_enabled,
    resolve_chatbot_provider,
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
    campaigns: Any = None
    providers: Any = None
    settings: Any = None
    create_deepseek_client: Callable[[], ModelClient] | None = None


def mount_chat(context: ChatMountContext) -> None:
    if not context.local_non_demo:
        return
    try:
        chat = FastAPI(
            openapi_url=None, docs_url=None, redoc_url=None, default_response_class=ChatJSONResponse
        )
        store = ChatStore(context.state_dir)
        settings_store = ChatbotSettingsStore(context.state_dir)
        sources = RunSources(context)
        classifier = (
            DeepSeekClassifier(context.create_deepseek_client)
            if context.create_deepseek_client is not None
            else None
        )
        service = ChatService(
            store,
            sources,
            classifier,
            reports=reports_enabled(),
            settings_store=settings_store,
            provider_resolver=lambda: (
                resolve_chatbot_provider(
                    settings_store.read(), context.settings, context.providers
                )[:3]
                if context.settings is not None
                else (
                    (
                        "deepseek"
                        if classifier is not None and settings_store.read().llm_enabled
                        else None
                    ),
                    settings_store.read().model or "deepseek-flash",
                    bool(classifier is not None and settings_store.read().llm_enabled),
                )
            ),
        )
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

    def _settings_read() -> ChatbotSettingsRead:
        cfg = settings_store.read()
        if context.settings is not None:
            active_prov, active_model, ready, reason = resolve_chatbot_provider(
                cfg, context.settings, context.providers
            )
        else:
            active_prov = "deepseek" if classifier is not None and cfg.llm_enabled else None
            active_model = cfg.model or ("deepseek-flash" if active_prov else None)
            ready = bool(classifier is not None and cfg.llm_enabled)
            reason = None if ready else ("llm_disabled" if not cfg.llm_enabled else "unavailable")
        return ChatbotSettingsRead(
            enabled=cfg.enabled,
            llm_enabled=cfg.llm_enabled,
            reports_enabled=cfg.reports_enabled,
            provider=cfg.provider,
            model=cfg.model,
            active_provider=active_prov,
            active_model=active_model,
            provider_ready=ready,
            reason=reason,
        )

    @chat.get("/status")
    def status(response: Response) -> dict[str, bool]:
        if not settings_store.path.is_file() and not chat_enabled():
            response.status_code = 404
            return {"enabled": False}
        cfg = settings_store.read()
        return {"enabled": cfg.enabled}

    @secured.get("/settings", response_model=ChatbotSettingsRead)
    def get_settings_route() -> ChatbotSettingsRead:
        return _settings_read()

    @secured.put("/settings", response_model=ChatbotSettingsRead)
    @secured.post("/settings", response_model=ChatbotSettingsRead)
    def update_settings_route(payload: ChatbotSettingsData) -> ChatbotSettingsRead:
        saved = settings_store.save(payload)
        service.reports = saved.reports_enabled
        return _settings_read()

    def _create_session_for_scope(payload: CreateSession) -> ChatSession:
        if not settings_store.read().enabled:
            raise ChatError(404, "chat_disabled", "Chatbot is disabled in Settings.")
        pin = None
        if isinstance(payload.scope, RunScope):
            pin, run = sources.resolve(payload.scope.run_key)
            if payload.expected_pin and pin.fingerprint() != payload.expected_pin:
                raise ChatError(
                    409, "source_changed", "Run source changed. Reopen Run details to continue."
                )
            return store.create(payload, pin, run.run.title)
        if isinstance(payload.scope, CampaignScope):
            pin, camp = sources.resolve_campaign(payload.scope.campaign_id)
            return store.create(payload, pin, camp.name)
        if isinstance(payload.scope, CompareScope):
            pin, records = sources.resolve_compare(payload.scope.run_keys)
            title = " vs ".join(r.run.title[:24] for r in records[:3])
            if len(records) > 3:
                title += f" (+{len(records) - 3})"
            return store.create(payload, pin, title)
        return store.create(payload, pin)

    @secured.post("/sessions", status_code=201)
    def create(payload: CreateSession) -> ChatSession:
        return _create_session_for_scope(payload)

    @secured.post("/sessions/campaign", status_code=201)
    def create_campaign(payload: CreateCampaignSession) -> ChatSession:
        return _create_session_for_scope(
            CreateSession(
                scope=CampaignScope(kind="campaign", campaign_id=payload.campaign_id),
                language=payload.language,
            )
        )

    @secured.post("/sessions/compare", status_code=201)
    def create_compare(payload: CreateCompareSession) -> ChatSession:
        return _create_session_for_scope(
            CreateSession(
                scope=CompareScope(kind="compare", run_keys=payload.run_keys),
                language=payload.language,
            )
        )

    @secured.get("/capabilities")
    def capabilities() -> dict[str, Any]:
        info = _settings_read()
        has_llm = bool(classifier is not None and info.llm_enabled and info.provider_ready)
        return {
            "provider": has_llm,
            "reports": bool(has_llm and info.reports_enabled),
            "active_provider": info.active_provider,
            "active_model": info.active_model,
            "provider_ready": info.provider_ready,
        }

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
                if (
                    c.kind == "excerpt"
                    and c.id == eid
                    and c.source is not None
                    and c.source.kind == state.pin.source.kind
                    and c.source.run_key == state.pin.source.run_key
                ):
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
