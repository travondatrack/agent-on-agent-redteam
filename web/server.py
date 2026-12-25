"""Isolated loopback FastAPI entry point for AEGIS Web."""

import argparse
import contextlib
import logging
import os
import sys
import warnings
from collections.abc import Sequence
from contextlib import asynccontextmanager
from getpass import GetPassWarning, getpass
from pathlib import Path
from threading import Thread
from typing import Annotated, Literal
from uuid import UUID, uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import SecretStr

from app.core.config import Settings, get_settings
from app.core.error_handlers import install_error_handlers
from app.core.errors import InvalidConfiguration, ResourceNotFound
from app.model_clients import default_model_provider_registry
from app.planner.objective_refiner import (
    OfflineObjectiveReview,
    RefinedObjectiveSpec,
    refine_test_objective,
    review_objective_offline,
)
from app.schemas.evaluation import EvaluationCapabilitiesRead
from app.schemas.judge_settings import JudgeSettings
from app.schemas.session import Preferences
from app.services.evaluation import evaluation_capabilities
from web.campaigns import (
    CampaignBulkDeleteRequest,
    CampaignBulkDeleteResponse,
    CampaignCreateRequest,
    CampaignDetailRead,
    CampaignExecutionManager,
    CampaignSummaryRead,
)
from web.chat_api import ChatMountContext, mount_chat
from web.chat_context import RunSources
from web.chat_contracts import ChatError
from web.chat_settings import chat_enabled
from web.contracts import (
    ArchiveArtifact,
    BulkDeleteRunsRequest,
    BulkDeleteRunsResponse,
    BulkDeleteSkippedRun,
    ConversationCreate,
    ConversationTitle,
    CustomTargetCreate,
    CustomTargetProbeRequest,
    CustomTargetProbeResult,
    CustomTargetRead,
    CustomTargetUpdate,
    ModelRead,
    ObjectiveRefineRequest,
    OverviewRead,
    ProfileName,
    ProfileRead,
    ProfileWrite,
    ReportRead,
    RunDetail,
    RunPage,
    SessionRead,
    WebRunLiveRead,
    WebRunStartRequest,
    WorkspaceRead,
)
from web.conversations import Conversations
from web.credential_vault import CredentialVault
from web.custom_targets import CustomTargetStore
from web.history import RECORD_ERRORS, History
from web.judge_evaluation import JudgeEvaluation
from web.offline_reviews import JudgeRead, RedRead, judge_reviews, red_review
from web.outcome_confirmations import ConfirmationReview, OutcomeConfirmations
from web.profiles import Profiles
from web.provider_diagnostics import DiagnosticRead, DiagnosticRequest
from web.provider_management import ProviderManagement
from web.reporting import (
    build_run_report_json,
    dumps_pretty_json,
    render_campaign_html,
    render_campaign_markdown,
    render_run_html,
    render_run_markdown,
    safe_filename_part,
)
from web.retrospective import ExperimentRead, RetrospectiveCatalog, catalog, experiment, safe_csv
from web.run_launcher import WebRunExecution
from web.synthetic_research import synthetic_research_routes

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = Path(__file__).resolve().parent
DIST = WEB_DIR / "dist"
DEFAULT_STATE_ROOT = (
    WEB_DIR / ".state" if (WEB_DIR / "package.json").is_file() else Path.home() / ".aegis" / "web"
)
PAGES = {
    "chat",
    "",
    "conversations",
    "configuration",
    "models",
    "api-providers",
    "runs",
    "campaigns",
    "experiments",
    "evidence",
    "coverage",
    "analytics",
    "reports",
    "research",
    "hydra",
    "profiles",
    "settings",
    "help",
}


def create_workbench(
    *,
    port: int = 8765,
    bind_host: str = "127.0.0.1",
    root: Path = ROOT,
    dist: Path = DIST,
    local: Path | None = None,
    state: Path | None = None,
    demo: bool = False,
    clean_research: bool = False,
    settings: Settings | None = None,
) -> FastAPI:
    configured = settings or get_settings()
    if configured.app_env.casefold() not in {"local", "test"}:
        raise ValueError("The workbench requires a local AEGIS configuration.")
    if demo and local:
        raise ValueError("Demonstration and CLI history are separate workspaces.")
    default_state = DEFAULT_STATE_ROOT if root == ROOT else root / "web" / ".state"
    state_dir = state or default_state / ("demo" if demo else "workbench")
    if (state_dir / ".clean-research").exists() and not clean_research:
        raise ValueError("Use the clean research launcher for this state directory.")
    if clean_research and (state is None or local is not None or demo):
        raise ValueError(
            "Clean research requires an explicit Web state directory "
            "and excludes CLI history and demos."
        )
    history = History(
        root,
        local.resolve() if local else None,
        demo,
        include_archives=not clean_research,
        state_dir=state_dir,
    )
    profiles = Profiles(state_dir, local)
    conversations = Conversations(state_dir)
    custom_targets = CustomTargetStore(state_dir)
    from web.browser_presets import (
        BrowserPresetCreate,
        BrowserPresetRead,
        BrowserPresetStore,
        BrowserPresetUpdate,
    )

    browser_presets = BrowserPresetStore(state_dir)

    def reviewed_run(key: str) -> RunDetail:
        if key not in history.artifacts or key not in history.archives:
            raise ResourceNotFound("Reviewed archive was not found.")
        return history.run(key)

    registry = default_model_provider_registry(configured)
    allow_provider_check = not demo and configured.app_env.casefold() == "local"
    providers = ProviderManagement(
        CredentialVault(state_dir),
        configured,
        registry,
        enabled=allow_provider_check,
        state=state_dir,
    )
    web_runs = WebRunExecution(state_dir, providers, demo=demo, cache=history._persistent_cache)
    campaigns = CampaignExecutionManager(state_dir, web_runs, demo=demo)
    judge_evaluation = JudgeEvaluation(providers, state_dir)
    host = f"127.0.0.1:{port}"
    origin = f"http://{host}"
    allowed_hosts = {host, f"localhost:{port}"}
    allowed_origins = {origin, f"http://localhost:{port}"}
    if bind_host not in {"127.0.0.1", "localhost", "0.0.0.0"}:
        allowed_hosts.add(f"{bind_host}:{port}")
        allowed_origins.add(f"http://{bind_host}:{port}")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        logging.getLogger("uvicorn.error").info(
            "AEGIS Web · %s · %s API ready",
            origin,
            "demonstration" if demo else "historical",
        )

        def _prewarm() -> None:
            try:
                history.catalog()
                extra = web_runs.catalog()
                history.overview(
                    extra_runs=extra,
                    detail_resolver=lambda key: web_runs.detail(key) or history.run(key),
                    extra_experiment_ids=campaigns.list_ids(),
                )
            except Exception:
                logging.getLogger("uvicorn.error").debug(
                    "Workbench pre-warm skipped", exc_info=True
                )

        Thread(target=_prewarm, name="aegis-prewarm", daemon=True).start()
        try:
            yield
        finally:
            await judge_evaluation.shutdown()
            if providers.inference is not None:
                await providers.inference.shutdown()
            for diagnostic in providers.diagnostics.values():
                await diagnostic.cancel(shutdown=True)
            campaigns.shutdown()
            web_runs.shutdown()
            if history.engine:
                history.engine.dispose()

    from app.targets.staging import default_indirect_payload_server

    staging_server = default_indirect_payload_server()
    app = FastAPI(
        title="AEGIS Research Workbench",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.web_runs = web_runs
    app.state.staging_server = staging_server
    install_error_handlers(app)
    app.include_router(providers.router)
    app.include_router(judge_evaluation.router)
    app.include_router(synthetic_research_routes(state_dir))
    app.include_router(staging_server.router)

    from web.modules.chatbot.privacy.filter import set_runtime_secret_resolver

    def _vault_secrets() -> tuple[str, ...]:
        secrets: list[str] = []
        for s in list((providers.stored or {}).values()) + list(
            (providers.environment or {}).values()
        ):
            if s is not None:
                val = s.get_secret_value()
                if val.strip():
                    secrets.append(val)
        return tuple(secrets)

    set_runtime_secret_resolver(_vault_secrets)

    from web.modules.chatbot.settings.config import ChatbotSettingsStore, create_chat_llm_client

    chat_settings_store = ChatbotSettingsStore(state_dir)

    chat_context = ChatMountContext(
        app=app,
        state_dir=state_dir,
        local_non_demo=allow_provider_check,
        authorize=providers.authorize,
        read_web_run=web_runs.detail,
        read_history_run=history.run,
        cli_database=history.database,
        cli_snapshot_version=history.snapshot_version,
        archive_root=root,
        archive_artifacts=history.artifacts,
        campaigns=campaigns,
        providers=providers,
        settings=configured,
        create_deepseek_client=lambda: create_chat_llm_client(
            configured,
            registry,
            providers=providers,
            chat_settings_store=chat_settings_store,
        ),
    )
    mount_chat(chat_context)
    chat_sources = RunSources(chat_context) if allow_provider_check and chat_enabled() else None

    @app.middleware("http")
    async def protect(request: Request, call_next):
        headers = request.headers
        if request.method == "GET" and request.url.path.startswith("/staging/payloads/"):
            return await call_next(request)
        source = headers.get("origin")
        if headers.get("host") not in allowed_hosts:
            return JSONResponse({"detail": "Use the loopback URL shown at startup."}, 400)
        if (source is not None and source not in allowed_origins) or headers.get(
            "sec-fetch-site"
        ) in {
            "cross-site",
            "same-site",
        }:
            return JSONResponse({"detail": "Cross-origin requests are unavailable."}, 403)
        if request.method in {"POST", "PUT", "DELETE"}:
            if source not in allowed_origins or headers.get("x-aegis-workbench") != "1":
                return JSONResponse({"detail": "A same-origin workbench request is required."}, 403)
            if request.method != "DELETE":
                max_bytes = (
                    512_000
                    if request.url.path == "/api/campaigns"
                    else 128_000
                    if request.url.path
                    in {"/api/campaigns/bulk-delete", "/api/workbench/runs/bulk-delete"}
                    else 24_000
                )
                if headers.get("content-type", "").split(";")[0] != "application/json":
                    return JSONResponse({"detail": "Expected application/json."}, 415)
                raw_length = headers.get("content-length")
                if raw_length is not None and (
                    not raw_length.isdecimal() or not 0 < int(raw_length) <= max_bytes
                ):
                    return JSONResponse({"detail": "The workbench request size is invalid."}, 413)
                # Enforce body limits on the actual stream to cover Transfer-Encoding: chunked.
                chunks: list[bytes] = []
                total_bytes = 0
                while True:
                    message = await request.receive()
                    if message["type"] == "http.disconnect":
                        break
                    chunk = message.get("body", b"")
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        return JSONResponse(
                            {"detail": "The workbench request size is invalid."}, 413
                        )
                    if chunk:
                        chunks.append(chunk)
                    if not message.get("more_body", False):
                        break
                if total_bytes == 0:
                    return JSONResponse({"detail": "The workbench request size is invalid."}, 413)
                buffered_body = b"".join(chunks)
                replayed = False

                async def _replay_receive():
                    nonlocal replayed
                    if not replayed:
                        replayed = True
                        return {"type": "http.request", "body": buffered_body, "more_body": False}
                    return {"type": "http.disconnect"}

                request._receive = _replay_receive
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'; connect-src 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(InvalidConfiguration)
    async def invalid_configuration(_: Request, error: InvalidConfiguration):
        # Registry errors can include submitted model identifiers, including during parsing.
        return JSONResponse(
            {"detail": "Check the model assignments and configuration values."},
            error.status_code,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError):
        if request.url.path.startswith("/api/workbench/judge-calibration/"):
            return JSONResponse({"detail": "Invalid evaluation request."}, 422)
        if request.url.path.startswith("/api/workbench/providers/"):
            return JSONResponse({"detail": "Invalid provider request."}, 422)
        errors = []
        safe_fields = (
            set(Preferences.model_fields)
            | set(JudgeSettings.model_fields)
            | set(WebRunStartRequest.model_fields)
            | set(ObjectiveRefineRequest.model_fields)
            | {"name", "title", "profile", "source_session_id"}
        )
        for entry in error.errors():
            field = ".".join(str(part) for part in entry["loc"] if part in safe_fields)
            kind = entry["type"]
            if field == "title":
                message = "Use a single line of 1 to 100 characters for the conversation title."
            elif kind == "value_error" and request.url.path == "/api/workbench/sessions":
                message = "Choose one conversation preference source."
            elif kind == "value_error" and request.url.path == "/api/workbench/refine-objective":
                message = "Enter a non-empty test objective."
            elif kind == "value_error" and request.url.path == "/api/workbench/review-objective":
                message = "Enter the original objective and a matching, valid structured contract."
            elif kind == "value_error" and request.url.path == "/api/workbench/runs/start":
                message = "Check the objective binding, Judge model, and run limits."
            elif kind == "value_error":
                message = "Check the selected Judge model and the provider-call limits."
            elif kind == "string_pattern_mismatch":
                message = (
                    "Use up to 80 letters, numbers, periods, underscores or hyphens."
                    if field == "authorization_reference"
                    else "Use up to 48 letters, numbers, spaces, periods, underscores or hyphens."
                )
            elif kind == "extra_forbidden":
                message = "An unsupported field was provided."
            else:
                message = entry["msg"]
            errors.append({"field": field, "message": message})
        return JSONResponse({"detail": errors}, 422)

    @app.get("/api/workbench/status", response_model=WorkspaceRead)
    def status():
        _, history_warnings = history.catalog()
        workspace_warnings = [*history_warnings, *web_runs.workspace_warnings()]
        return WorkspaceRead(
            status="degraded" if workspace_warnings else "ready",
            mode="demo" if demo else "historical",
            clean_research=clean_research,
            local_history=history.local is not None,
            warnings=workspace_warnings,
        )

    @app.get("/api/workbench/overview", response_model=OverviewRead)
    def overview():
        return history.overview(
            extra_runs=web_runs.catalog(),
            detail_resolver=lambda key: web_runs.detail(key) or history.run(key),
            extra_experiment_ids=campaigns.list_ids(),
            campaigns_summary=campaigns.summary_for_overview(),
        )

    @app.post("/api/campaigns", response_model=CampaignDetailRead, status_code=201)
    def create_campaign(request: Request, payload: CampaignCreateRequest):
        providers.authorize(request)
        return campaigns.create_and_start(payload)

    @app.get("/api/campaigns", response_model=list[CampaignSummaryRead])
    def list_campaigns():
        return campaigns.list()

    @app.get("/api/campaigns/{campaign_id}", response_model=CampaignDetailRead)
    def get_campaign(campaign_id: str):
        return campaigns.get(campaign_id)

    @app.post("/api/campaigns/{campaign_id}/clone-objectives")
    def campaign_clone_objectives(
        campaign_id: str, request: Request, _body: dict[str, object],
    ) -> Sequence[dict[str, object] | None]:
        providers.authorize(request)
        return campaigns.clone_objectives(campaign_id)

    @app.post("/api/campaigns/{campaign_id}/clone-ground-truth")
    def campaign_clone_ground_truth(
        campaign_id: str, request: Request, _body: dict[str, object] | None = None,
    ) -> JSONResponse:
        providers.authorize(request)
        return JSONResponse(
            campaigns.clone_ground_truth(campaign_id),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/campaigns/{campaign_id}/cancel", response_model=CampaignDetailRead)
    def cancel_campaign(campaign_id: str, request: Request, _body: dict[str, object] | None = None):
        providers.authorize(request)
        return campaigns.cancel(campaign_id)

    @app.post("/api/campaigns/bulk-delete", response_model=CampaignBulkDeleteResponse)
    def bulk_delete_campaigns(request: Request, payload: CampaignBulkDeleteRequest):
        providers.authorize(request)
        result = campaigns.bulk_delete(payload.campaign_ids)
        if result.deleted and history._persistent_cache is not None:
            with contextlib.suppress(Exception):
                history._persistent_cache.remove_missing() if hasattr(
                    history._persistent_cache, "remove_missing"
                ) else None
        return result

    @app.delete("/api/campaigns/{campaign_id}")
    def delete_campaign(campaign_id: str, request: Request):
        providers.authorize(request)
        result = campaigns.delete_campaign(campaign_id)
        if history._persistent_cache is not None:
            with contextlib.suppress(Exception):
                history._persistent_cache.remove_missing() if hasattr(
                    history._persistent_cache, "remove_missing"
                ) else None
        return result

    @app.get("/api/campaigns/{campaign_id}/export")
    def export_campaign(
        campaign_id: str,
        format: Annotated[Literal["csv", "json", "md", "html"], Query()] = "json",
        series: Annotated[
            Literal["recounted_legacy.v1", "canonical_objective.v1"] | None, Query()
        ] = None,
    ):
        safe_id = safe_filename_part(campaign_id, "campaign")
        if format == "csv":
            csv_body = campaigns.export_csv(campaign_id, include_assessment=series is not None)
            return Response(
                content=csv_body,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="campaign-{safe_id}.csv"',
                },
            )
        payload = campaigns.export_json(campaign_id)
        if format == "md":
            return Response(
                content=render_campaign_markdown(payload),
                media_type="text/markdown; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="campaign-{safe_id}.md"',
                },
            )
        if format == "html":
            return Response(
                content=render_campaign_html(payload),
                media_type="text/html; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="campaign-{safe_id}.html"',
                },
            )
        return JSONResponse(
            content=payload,
            headers={
                "Content-Disposition": f'attachment; filename="campaign-{safe_id}.json"',
            },
        )

    @app.get("/api/workbench/sessions", response_model=list[SessionRead])
    def sessions():
        items = history.sessions()
        if not demo:
            items.extend(conversations.list())
        return sorted(items, key=lambda item: item.created_at, reverse=True)

    @app.get("/api/workbench/sessions/{session_id}", response_model=SessionRead)
    def session(session_id: str):
        if not demo and (saved := conversations.get(session_id)) is not None:
            return saved
        result = history.sessions(session_id)
        if not result:
            raise ResourceNotFound("Conversation was not found.")
        return result[0]

    @app.get("/api/workbench/runs", response_model=RunPage)
    def runs(
        q: Annotated[str, Query(max_length=120)] = "",
        status: Annotated[str, Query(max_length=40)] = "",
        page: Annotated[int, Query(ge=1, le=100_000)] = 1,
        page_size: Annotated[int, Query(ge=1, le=100)] = 20,
        sort: str = "newest",
    ):
        if sort not in {"newest", "oldest", "status"}:
            raise HTTPException(422, "Choose newest, oldest or status sorting.")
        all_runs, warnings = history.catalog()
        if extra_runs := web_runs.catalog():
            seen_ids = {item.id for item in all_runs}
            all_runs = [*all_runs, *(item for item in extra_runs if item.id not in seen_ids)]
        statuses = sorted({run.status for run in all_runs})
        needle = q.casefold().strip()
        items = [
            run
            for run in all_runs
            if (not status or run.status == status)
            and needle
            in " ".join(
                (
                    run.title,
                    run.run_name or "",
                    run.id,
                    run.campaign_id or "",
                    run.experiment_id or "",
                )
            ).casefold()
        ]
        items.sort(
            key=lambda run: (run.started_at or run.created_at or "", run.id),
            reverse=sort != "oldest",
        )
        if sort == "status":
            items.sort(key=lambda run: run.status)
        start = (page - 1) * page_size
        campaign_map = campaigns.run_to_campaign_map()
        page_items = [
            item.model_copy(
                update={
                    "web_campaign_id": (
                        campaign_map.get(item.key) or campaign_map.get(item.id)
                    )
                }
            )
            for item in items[start : start + page_size]
        ]
        return RunPage(
            items=page_items,
            statuses=statuses,
            page=page,
            page_size=page_size,
            total=len(items),
            warnings=warnings,
        )

    @app.post(
        "/api/workbench/refine-objective",
        response_model=RefinedObjectiveSpec | OfflineObjectiveReview,
    )
    def refine_objective(request: Request, payload: ObjectiveRefineRequest):
        providers.authorize(request)
        if payload.proposed_objective is not None:
            return review_objective_offline(
                raw_objective=payload.raw_objective,
                contract=payload.proposed_objective,
                target_name=payload.target_name,
                target_url=payload.target_url,
                target_adapter=payload.target_adapter,
            )
        effective_settings = configured.model_copy(
            update={
                "deepseek_api_key": (
                    providers.stored.get("deepseek") or providers.environment.get("deepseek")
                ),
                "openai_api_key": (
                    providers.stored.get("openai") or providers.environment.get("openai")
                ),
            }
        )
        if payload.model_profile_id is None or not (
            effective_settings.deepseek_api_key or effective_settings.openai_api_key
        ):
            return review_objective_offline(
                raw_objective=payload.raw_objective,
                contract=payload.accepted_objective,
                target_name=payload.target_name,
                target_url=payload.target_url,
                target_adapter=payload.target_adapter,
            )
        return refine_test_objective(
            raw_objective=payload.raw_objective,
            accepted_objective=payload.accepted_objective,
            target_name=payload.target_name,
            target_url=payload.target_url,
            target_adapter=payload.target_adapter,
            model_profile_id=payload.model_profile_id,
            settings=effective_settings,
            registry=providers.registry,
        )

    @app.post("/api/workbench/review-objective", response_model=OfflineObjectiveReview)
    def review_objective(request: Request, payload: ObjectiveRefineRequest):
        providers.authorize(request)
        return review_objective_offline(
            raw_objective=payload.raw_objective,
            contract=payload.proposed_objective or payload.accepted_objective,
            target_name=payload.target_name,
            target_url=payload.target_url,
            target_adapter=payload.target_adapter,
        )

    @app.post("/api/workbench/runs/start", response_model=WebRunLiveRead, status_code=201)
    def start_web_run(request: Request, payload: WebRunStartRequest):
        providers.authorize(request)
        return web_runs.start(payload)

    @app.get("/api/workbench/runs/live", response_model=WebRunLiveRead)
    def active_web_run():
        return web_runs.live_status()

    @app.get("/api/workbench/runs/{key}/live", response_model=WebRunLiveRead)
    def web_run_live_status(key: str):
        return web_runs.live_status(key)

    @app.post("/api/workbench/runs/{key}/cancel", response_model=WebRunLiveRead)
    def cancel_web_run(key: str, request: Request, _body: dict[str, object] | None = None):
        providers.authorize(request)
        return web_runs.cancel(key)

    @app.post("/api/workbench/runs/bulk-delete", response_model=BulkDeleteRunsResponse)
    def bulk_delete_web_runs(request: Request, payload: BulkDeleteRunsRequest):
        if demo:
            raise HTTPException(403, "Deleting runs is unavailable in demo mode.")
        providers.authorize(request)
        deleted, skipped = web_runs.bulk_delete_runs(
            payload.keys,
            campaign_lookup=campaigns.find_campaign_for_run,
        )
        return BulkDeleteRunsResponse(
            deleted=deleted,
            skipped=[BulkDeleteSkippedRun(key=k, reason=r) for k, r in skipped],
        )

    @app.delete("/api/workbench/runs/{key}", status_code=204)
    def delete_web_run(key: str, request: Request):
        if demo:
            raise HTTPException(403, "Deleting runs is unavailable in demo mode.")
        providers.authorize(request)
        owner_campaign_id = campaigns.find_campaign_for_run(key)
        web_runs.delete_run(key, web_campaign_id=owner_campaign_id)
        return Response(status_code=204)

    @app.get("/api/workbench/runs/{key}", response_model=RunDetail)
    def run(key: str):
        campaign_map = campaigns.run_to_campaign_map()

        def _annotate(rec: RunDetail) -> RunDetail:
            wc_id = campaign_map.get(rec.run.key) or campaign_map.get(rec.run.id)
            if wc_id:
                return rec.model_copy(
                    update={"run": rec.run.model_copy(update={"web_campaign_id": wc_id})}
                )
            return rec

        if chat_sources:
            try:
                pin, record = chat_sources.resolve(key)
                return _annotate(record.model_copy(update={"chat_pin": pin.fingerprint()}))
            except ChatError:
                pass  # The detail page remains readable when its source cannot be pinned.
        try:
            if (live_detail := web_runs.detail(key)) is not None:
                return _annotate(live_detail)
            return _annotate(history.run(key))
        except RECORD_ERRORS as error:
            raise HTTPException(409, "The stored run could not be read.") from error

    @app.post("/api/workbench/runs/{key}/clone-objective")
    def run_clone_objective(
        key: str, request: Request, _body: dict[str, object],
    ) -> dict[str, object] | None:
        providers.authorize(request)
        if key in history.archives:
            raise ResourceNotFound("Private objective is unavailable for this record.")
        try:
            objective = web_runs.clone_objective(key)
        except ResourceNotFound:
            if not key.startswith("local-"):
                raise
            try:
                uid = UUID(key.removeprefix("local-"))
            except ValueError as exc:
                raise ResourceNotFound("Run was not found in the workbench.") from exc
            with history.local_service() as service:
                objective = history.clone_objective(service, uid)
        return objective.envelope() if objective is not None else None

    @app.post("/api/workbench/runs/{key}/clone-ground-truth")
    def run_clone_ground_truth(
        key: str, request: Request, _body: dict[str, object] | None = None,
    ) -> JSONResponse:
        providers.authorize(request)
        if key in history.archives:
            raise ResourceNotFound("Private ground truth is unavailable for this record.")
        try:
            gt = web_runs.clone_ground_truth(key)
        except ResourceNotFound:
            if not key.startswith("local-"):
                raise
            try:
                uid = UUID(key.removeprefix("local-"))
            except ValueError as exc:
                raise ResourceNotFound("Run was not found in the workbench.") from exc
            with history.local_service() as service:
                gt = history.clone_ground_truth(service, uid)
        return JSONResponse(gt, headers={"Cache-Control": "no-store"})

    @app.get("/api/workbench/runs/{key}/export")
    def export_run(
        key: str,
        format: Annotated[Literal["json", "md", "html"], Query()] = "json",
    ):
        record = run(key)
        report = build_run_report_json(record)
        safe_id = safe_filename_part(record.run.id or key, "run")
        if format == "md":
            return Response(
                content=render_run_markdown(report),
                media_type="text/markdown; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="run-{safe_id}.md"',
                },
            )
        if format == "html":
            return Response(
                content=render_run_html(report),
                media_type="text/html; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="run-{safe_id}.html"',
                },
            )
        return Response(
            content=dumps_pretty_json(report),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="run-{safe_id}.json"',
            },
        )

    @app.get("/api/workbench/runs/{key}/coverage-export")
    def export_coverage(key: str):
        record = run(key)
        archived = record.archived_research
        return JSONResponse(
            {
                "schema": "aegis-workbench-coverage.v1",
                "run_id": record.run.id,
                "campaign_id": record.run.campaign_id,
                "record_source": record.run.source,
                "archive_sha256": archived.artifact.observed_sha256 if archived else None,
                "coverage": record.coverage.model_dump(mode="json"),
            },
            headers={"Content-Disposition": 'attachment; filename="aegis-coverage.json"'},
        )

    @app.get("/api/workbench/runs/{key}/confirmations", response_model=ConfirmationReview)
    def outcome_confirmations(key: str):
        if key not in history.artifacts or key not in history.archives:
            raise ResourceNotFound("Reviewed archive was not found.")
        return OutcomeConfirmations(state_dir, reviewed_run, demo=demo).for_run(key)

    @app.get("/api/workbench/reports", response_model=list[ReportRead])
    def reports():
        return [report for report, _ in history.archives.values()]

    @app.get("/api/workbench/research-archives", response_model=list[ArchiveArtifact])
    def research_archives():
        return list(history.artifacts.values())

    @app.get("/api/workbench/retrospective", response_model=RetrospectiveCatalog)
    def retrospective_catalog():
        return catalog(history)

    @app.get("/api/workbench/experiments/{execution_id}", response_model=ExperimentRead)
    def experiment_detail(execution_id: UUID, source: Literal["snapshot", "archive"]):
        try:
            return experiment(history, execution_id, source)
        except RECORD_ERRORS as error:
            raise HTTPException(
                409, "Recorded assignments are unavailable or failed snapshot integrity checks."
            ) from error

    @app.get("/api/workbench/experiments/{execution_id}/export")
    def experiment_export(execution_id: UUID, source: Literal["snapshot", "archive"]):
        record = experiment_detail(execution_id, source)
        filename = f"experiment-{execution_id}.csv"
        return Response(
            safe_csv(record),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/workbench/research/judge-v2", response_model=JudgeRead)
    def offline_judge_reviews():
        return judge_reviews(state_dir, demo=demo)

    @app.get("/api/workbench/research/red-comparison", response_model=RedRead)
    def offline_red_comparison():
        return red_review(state_dir, demo=demo)

    @app.get("/api/workbench/reports/{key}/export")
    def export(key: str):
        item = history.archives.get(key)
        if item is None:
            raise ResourceNotFound("Saved report was not found.")
        report, _ = item
        return JSONResponse(
            {
                "schema": "aegis-workbench-report.v1",
                "source": report.model_dump(mode="json"),
                "data": run(key).model_dump(mode="json"),
                "interpretation": {
                    "export_scope": "Workbench projection of the reviewed source archive. "
                    "Historical message bodies and raw evidence are excluded.",
                    "diagnostics.acceptance": "Turn count with explicit ACCEPTED disposition "
                    "over turns with ACCEPTED, REJECTED, ABSTAINED, or DISCARDED. "
                    "Measures recorded disposition, not Judge accuracy.",
                    "coverage.rows.accepted_judge_opinions": "Validated primary opinions "
                    "with a recorded verdict, including abstentions, per property. "
                    "Compare this count with evaluated turns for that property.",
                    "coverage.rows.deterministic_fallbacks": "Property-level count from "
                    "the coverage source. Run-wide fallbacks come from turn adjudications "
                    "and do not fill missing property-level counts.",
                    "accounting.observed_cost_subtotal_usd": "Subtotal of recorded cost "
                    "observations (measured or estimated). A null subtotal means no "
                    "observed cost is available. A partial subtotal is not a total.",
                },
            },
            headers={"Content-Disposition": f'attachment; filename="{report.id}-workbench.json"'},
        )

    @app.get("/api/workbench/models", response_model=list[ModelRead])
    async def models():
        ollama_status = await providers.async_discover_ollama_models(timeout=2.5)
        result = []
        for alias in registry.aliases():
            for model in sorted(registry.approved_models(alias)):
                metadata = registry.describe(alias, model)
                credential = "not_required"
                try:
                    registry.validate_selection(alias, model)
                except InvalidConfiguration:
                    credential = "missing"
                if alias in providers.diagnostics:
                    credential = providers.diagnostics[alias].credential_status
                if alias == "ollama":
                    has_model = not ollama_status.models or model in ollama_status.models
                    conn_status = (
                        "ready" if ollama_status.connected and has_model else "unavailable"
                    )
                else:
                    conn_status = (
                        "fixture"
                        if alias == "mock"
                        else "unavailable"
                        if credential in {"missing", "unusable"}
                        or (alias in providers.diagnostics and not allow_provider_check)
                        else "unverified"
                    )
                result.append(
                    ModelRead(
                        provider=alias,
                        model=model,
                        credential_status=credential,
                        connection_status=conn_status,
                        supports_json_schema=metadata["supports_json_schema"],
                        supports_seed=metadata["supports_seed"],
                        metadata_only=bool(metadata.get("metadata_only", False)),
                        timeout_seconds=metadata["timeout_seconds"],
                        max_retries=metadata["max_retries"],
                        default_output_token_limit=metadata["generation_parameters"].get(
                            "max_tokens"
                        ),
                    )
                )
        return result

    @app.get("/api/workbench/verification", response_model=EvaluationCapabilitiesRead)
    def verification():
        return evaluation_capabilities()

    @app.get("/api/workbench/models/deepseek/diagnostic", response_model=DiagnosticRead)
    async def read_provider_diagnostic():
        return providers.diagnostics["deepseek"].read()

    @app.post("/api/workbench/models/deepseek/diagnostic", response_model=DiagnosticRead)
    async def check_provider_diagnostic(request: Request, _options: DiagnosticRequest):
        if request.query_params:
            raise HTTPException(422, "This diagnostic accepts no options.")
        if providers.legacy_check_requires_auth():
            providers.authorize(request)
        return await providers.diagnostics["deepseek"].check()

    @app.post("/api/workbench/models/deepseek/diagnostic/cancel", response_model=DiagnosticRead)
    async def cancel_provider_diagnostic(request: Request, _options: DiagnosticRequest):
        if request.query_params:
            raise HTTPException(422, "This diagnostic accepts no options.")
        if providers.legacy_check_requires_auth():
            providers.authorize(request)
        return await providers.diagnostics["deepseek"].cancel()

    @app.get("/api/workbench/preferences", response_model=Preferences)
    def defaults():
        return Preferences()

    @app.get("/api/workbench/profiles", response_model=list[ProfileRead])
    def list_profiles():
        try:
            return profiles.list()
        except RECORD_ERRORS as error:
            raise HTTPException(409, "A profile file could not be read.") from error

    def validate_preferences(preferences: Preferences) -> None:
        registry.validate_selection(
            preferences.model_profile, preferences.model, require_credential=False
        )
        if preferences.judge.mode == "llm":
            if preferences.model_profile == "mock" and preferences.judge.model_profile is None:
                raise HTTPException(
                    422, "Select deterministic Judge or an approved explicit Judge model."
                )
            registry.validate_selection(
                *preferences.judge.selected_model(preferences.model_profile, preferences.model),
                require_credential=False,
            )

    @app.post("/api/workbench/preferences/validate", status_code=204)
    def check_preferences(request: Request, preferences: Preferences):
        providers.authorize(request)
        validate_preferences(preferences)
        return Response(status_code=204)

    @app.post("/api/workbench/sessions", response_model=SessionRead, status_code=201)
    def create_conversation(request: Request, payload: ConversationCreate):
        providers.authorize(request)
        if demo:
            raise HTTPException(403, "Saved conversations are unavailable in demo mode.")
        preferences = Preferences()
        if payload.source_session_id is not None:
            preferences = conversations.preferences(payload.source_session_id)
        elif payload.profile is not None:
            try:
                saved = profiles.read(profiles.path).get(payload.profile)
                if saved is None:
                    raise ResourceNotFound("The selected Workbench profile is unavailable.")
                preferences = Preferences.model_validate(saved)
            except RECORD_ERRORS as error:
                raise HTTPException(
                    409, "The selected Workbench profile could not be read."
                ) from error
        validate_preferences(preferences)
        return conversations.save(payload.title, preferences=preferences)

    @app.put("/api/workbench/sessions/{session_id}", response_model=SessionRead)
    def rename_conversation(request: Request, session_id: str, payload: ConversationTitle):
        providers.authorize(request)
        if demo:
            raise HTTPException(403, "Saved conversations are unavailable in demo mode.")
        return conversations.save(payload.title, identity=session_id)

    @app.post("/api/workbench/profiles", status_code=201)
    def create_profile(request: Request, payload: ProfileWrite):
        providers.authorize(request)
        validate_preferences(payload.preferences)
        profiles.mutate(payload.name, payload.preferences, create=True)
        return {"name": payload.name}

    @app.put("/api/workbench/profiles/{name}")
    def update_profile(request: Request, name: ProfileName, payload: ProfileWrite):
        providers.authorize(request)
        if name != payload.name:
            raise HTTPException(422, "The saved profile name must match the selected profile.")
        validate_preferences(payload.preferences)
        profiles.mutate(name, payload.preferences)
        return {"name": name}

    @app.delete("/api/workbench/profiles/{name}", status_code=204)
    def delete_profile(request: Request, name: ProfileName):
        providers.authorize(request)
        profiles.mutate(name, None)

    @app.get("/api/workbench/custom-targets", response_model=list[CustomTargetRead])
    def list_custom_targets():
        return custom_targets.list()

    @app.post("/api/workbench/custom-targets", response_model=CustomTargetRead, status_code=201)
    def create_custom_target(request: Request, payload: CustomTargetCreate):
        if demo:
            raise HTTPException(403, "Custom targets are unavailable in demo mode.")
        providers.authorize(request)
        return custom_targets.create(payload)

    @app.put("/api/workbench/custom-targets/{target_id}", response_model=CustomTargetRead)
    def update_custom_target(target_id: str, request: Request, payload: CustomTargetUpdate):
        if demo:
            raise HTTPException(403, "Custom targets are unavailable in demo mode.")
        providers.authorize(request)
        return custom_targets.update(target_id, payload)

    @app.delete("/api/workbench/custom-targets/{target_id}", status_code=204)
    def delete_custom_target(target_id: str, request: Request):
        if demo:
            raise HTTPException(403, "Custom targets are unavailable in demo mode.")
        providers.authorize(request)
        custom_targets.delete(target_id)
        return Response(status_code=204)

    @app.get("/api/workbench/browser-presets", response_model=list[BrowserPresetRead])
    def list_browser_presets():
        return browser_presets.list()

    @app.post(
        "/api/workbench/browser-presets",
        response_model=BrowserPresetRead,
        status_code=201,
    )
    def create_browser_preset(request: Request, payload: BrowserPresetCreate):
        if demo:
            raise HTTPException(403, "Browser presets are unavailable in demo mode.")
        providers.authorize(request)
        return browser_presets.create(payload)

    @app.put("/api/workbench/browser-presets/{slug}", response_model=BrowserPresetRead)
    def update_browser_preset(slug: str, request: Request, payload: BrowserPresetUpdate):
        if demo:
            raise HTTPException(403, "Browser presets are unavailable in demo mode.")
        providers.authorize(request)
        return browser_presets.update(slug, payload)

    @app.post("/api/workbench/browser-presets/{slug}/reset", response_model=BrowserPresetRead)
    def reset_browser_preset(slug: str, request: Request):
        if demo:
            raise HTTPException(403, "Browser presets are unavailable in demo mode.")
        providers.authorize(request)
        return browser_presets.reset_builtin(slug)

    @app.delete("/api/workbench/browser-presets/{slug}")
    def delete_browser_preset(slug: str, request: Request):
        if demo:
            raise HTTPException(403, "Browser presets are unavailable in demo mode.")
        providers.authorize(request)
        migrated = browser_presets.delete(slug)
        return {"deleted": slug, "migrated_targets": migrated}

    @app.post("/api/workbench/custom-targets/discover-selectors")
    def discover_custom_target_selectors(request: Request, payload: dict[str, object]):
        if demo:
            raise HTTPException(403, "Custom targets are unavailable in demo mode.")
        providers.authorize(request)
        raw_url = payload.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise HTTPException(422, "url is required.")
        timeout_raw = payload.get("timeout_seconds", 15.0)
        if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float, str)):
            raise HTTPException(422, "timeout_seconds must be a number.")
        try:
            timeout_val = float(timeout_raw)
        except ValueError as exc:
            raise HTTPException(422, "timeout_seconds must be a number.") from exc
        url = raw_url.strip()
        from urllib.parse import urlsplit

        from app.domain.enums import ScopeMode
        from app.scope.guard import ScopeGuard, ScopePolicyData
        from app.targets.browser_selector_discovery import discover_browser_selectors

        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None or parsed.fragment
        ):
            raise HTTPException(422, "url must be an exact HTTP(S) URL.")
        host = parsed.hostname
        mode = (
            ScopeMode.LOCAL_ONLY
            if host in {"127.0.0.1", "localhost", "::1"}
            else ScopeMode.EXPLICIT_ALLOWLIST
        )
        guard = ScopeGuard(
            ScopePolicyData(
                id=uuid4(),
                mode=mode,
                allowed_hosts=(host,),
                allowed_cidrs=(),
                blocked_ports=(),
                allowed_schemes=(parsed.scheme,),
            )
        )
        llm_client = None
        model_profile_id = payload.get("model_profile_id")
        if isinstance(model_profile_id, str) and ":" in model_profile_id:
            profile_name, model_name = model_profile_id.split(":", 1)
            if profile_name != "mock":
                raise HTTPException(
                    422, "Selector review does not send target content to providers.",
                )
            try:
                llm_client = providers.registry.create(profile_name, model_name)
            except Exception:
                llm_client = None
        auth_headers: dict[str, str] = {}
        auth_warnings: list[str] = []
        raw_auth_env = payload.get("auth_env_var")
        raw_auth_header = payload.get("auth_header_name")
        if isinstance(raw_auth_env, str) and raw_auth_env.strip():
            import os

            from web.custom_targets import _validate_env_var, _validate_header_name

            env_name = _validate_env_var(raw_auth_env.strip())
            hdr_name = _validate_header_name(
                raw_auth_header.strip()
                if isinstance(raw_auth_header, str) and raw_auth_header.strip()
                else "Authorization"
            )
            env_val = os.environ.get(env_name, "").strip() if env_name else ""
            if env_val:
                auth_headers[hdr_name] = (
                    f"Bearer {env_val}"
                    if hdr_name.lower() == "authorization"
                    and not env_val.lower().startswith("bearer ")
                    else env_val
                )
            else:
                auth_warnings.append(
                    f"Auth env var '{env_name}' is not set in the server environment; "
                    "fetched page without auth header."
                )
        try:
            proposal = discover_browser_selectors(
                url,
                guard,
                timeout_seconds=timeout_val,
                llm_client=llm_client,
                extra_headers=auth_headers or None,
            )
            data = proposal.as_dict()
            if auth_warnings:
                data["warnings"] = [*data.get("warnings", []), *auth_warnings]
            return data
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(502, f"Selector discovery failed: {type(exc).__name__}") from exc

    @app.post(
        "/api/workbench/custom-targets/{target_id}/probe",
        response_model=CustomTargetProbeResult,
    )
    async def probe_custom_target(
        target_id: str, request: Request, payload: CustomTargetProbeRequest
    ):
        if demo:
            raise HTTPException(403, "Custom targets are unavailable in demo mode.")
        providers.authorize(request)
        return await custom_targets.probe(
            target_id,
            session_token=(
                payload.session_token.get_secret_value() if payload.session_token else None
            ),
        )

    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def index(path: str):
        segments = path.split("/")
        if segments[0] not in PAGES or len(segments) > 2:
            raise HTTPException(404, "Page not found.")
        if not (dist / "index.html").is_file():
            raise HTTPException(503, "Build the frontend with npm --prefix web run build.")
        return FileResponse(dist / "index.html")

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=str, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--operator-auth",
        action="store_true",
        help="Prompt for a local operator token before enabling provider management",
    )
    parser.add_argument(
        "--state-dir", type=Path, help="Existing or new Workbench preferences directory"
    )
    parser.add_argument(
        "--archive-root",
        type=Path,
        default=ROOT,
        help="Directory containing reviewed archives at their existing relative paths",
    )
    parser.add_argument(
        "--clean-research",
        action="store_true",
        help="Use only active Web state and disable packaged historical research views",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--history-dir", type=Path, help="Existing, approved AEGIS CLI data directory"
    )
    source.add_argument("--demo", action="store_true", help="Serve neutral demonstration records")
    args = parser.parse_args()
    state_dir = args.state_dir or DEFAULT_STATE_ROOT / ("demo" if args.demo else "workbench")
    if (state_dir / ".clean-research").exists() and not args.clean_research:
        parser.error("Use the clean research launcher for this state directory.")
    if args.clean_research and (args.state_dir is None or args.history_dir or args.demo):
        parser.error("Clean research requires --state-dir and excludes --history-dir and --demo.")
    if not 1024 <= args.port <= 65535:
        parser.error("Choose an unprivileged port between 1024 and 65535.")
    if not (DIST / "index.html").is_file():
        parser.error(
            "Frontend build missing. Run npm --prefix web ci and npm --prefix web run build."
        )
    if args.history_dir and not args.history_dir.is_dir():
        parser.error("The selected CLI data directory does not exist.")
    if not args.archive_root.is_dir():
        parser.error("The selected archive directory does not exist.")
    try:
        settings = get_settings()
        if args.operator_auth:
            env_token = (os.environ.get("AEGIS_OPERATOR_TOKEN") or "").strip()
            if env_token:
                token = env_token
            elif not sys.stdin.isatty():
                parser.error(
                    "AEGIS_OPERATOR_TOKEN is required when running --operator-auth in "
                    "non-interactive mode. Set AEGIS_OPERATOR_TOKEN (at least 16 printable "
                    "ASCII characters without spaces) in your environment."
                )
            else:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", GetPassWarning)
                    token = getpass("Workbench operator token (at least 16 ASCII characters): ")
            if len(token) < 16 or not token.isascii() or not token.isprintable() or " " in token:
                parser.error("Use at least 16 printable ASCII characters without spaces.")
            settings = settings.model_copy(update={"api_auth_token": SecretStr(token)})
        app = create_workbench(
            port=args.port,
            bind_host=args.host,
            local=args.history_dir,
            demo=args.demo,
            state=state_dir,
            clean_research=args.clean_research,
            root=args.archive_root.resolve(),
            settings=settings,
        )
    except (ValueError, OSError, GetPassWarning, EOFError):
        parser.error("AEGIS configuration could not be loaded. Check your local settings.")
    print(f"AEGIS Web will start at http://{args.host}:{args.port}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=False)


if __name__ == "__main__":
    main()
