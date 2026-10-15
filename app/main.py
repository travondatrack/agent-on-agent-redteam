import logging
import secrets

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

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
    if configured.app_env.casefold() not in {"local", "test"}:

        @application.middleware("http")
        async def authenticate_request(
            request: Request, call_next: RequestResponseEndpoint
        ) -> Response:
            if request.url.path != "/health":
                header = request.headers.get("authorization", "").split(" ", 1)
                assert configured.api_auth_token is not None
                if (
                    len(header) != 2
                    or header[0].casefold() != "bearer"
                    or not secrets.compare_digest(
                        header[1].encode(), configured.api_auth_token.get_secret_value().encode()
                    )
                ):
                    return JSONResponse(
                        status_code=401,
                        content={
                            "error": {
                                "code": "authentication_required",
                                "message": "Valid server authentication is required",
                                "details": {},
                            }
                        },
                        headers={"WWW-Authenticate": "Bearer"},
                    )
            return await call_next(request)

    install_error_handlers(application)
    application.include_router(health.router)
    application.include_router(campaigns.router)
    application.include_router(targets.router)
    application.include_router(runs.router)
    application.include_router(evaluation.router)
    return application


app = create_app()
