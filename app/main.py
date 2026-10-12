import logging

from fastapi import FastAPI

from app.api.errors import install_error_handlers
from app.api.routes import campaigns, evaluation, health, runs, targets
from app.core.config import Settings, get_settings


def create_app(settings: Settings | None = None) -> FastAPI:
    configured = settings or get_settings()
    logging.basicConfig(
        level=configured.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    application = FastAPI(
        title="Agent-on-Agent Red Teaming Platform API",
        version=configured.app_version,
        summary="Execution API for authorized local and lab red-team campaigns.",
    )
    application.dependency_overrides[get_settings] = lambda: configured
    install_error_handlers(application)
    application.include_router(health.router)
    application.include_router(campaigns.router)
    application.include_router(targets.router)
    application.include_router(runs.router)
    application.include_router(evaluation.router)
    return application


app = create_app()
