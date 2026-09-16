import logging

from fastapi import FastAPI

from app.api.errors import install_error_handlers
from app.api.routes import campaigns, health, runs, targets
from app.core.config import get_settings


def create_app() -> FastAPI:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    application = FastAPI(
        title="Agent-on-Agent Red Teaming Platform API",
        version=settings.app_version,
        summary="Execution API for authorized local and lab red-team campaigns.",
    )
    install_error_handlers(application)
    application.include_router(health.router)
    application.include_router(campaigns.router)
    application.include_router(targets.router)
    application.include_router(runs.router)
    return application


app = create_app()
