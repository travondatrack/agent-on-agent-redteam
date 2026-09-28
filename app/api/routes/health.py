from typing import Annotated, Any, Protocol, cast

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from redis import Redis
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.session import get_db
from app.schemas.health import HealthResponse, ReadinessResponse

router = APIRouter(tags=["health"])


class _Closable(Protocol):
    def close(self) -> None: ...


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    settings = get_settings()
    return HealthResponse(status="ok", service=settings.app_name, version=settings.app_version)


@router.get(
    "/readiness",
    response_model=ReadinessResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
)
def readiness(
    session: Annotated[Session, Depends(get_db)],
) -> ReadinessResponse | JSONResponse:
    components: dict[str, dict[str, Any]] = {}
    try:
        session.execute(text("SELECT 1"))
        components["postgresql"] = {"ready": True}
    except Exception as exc:
        session.rollback()
        components["postgresql"] = {"ready": False, "error_type": type(exc).__name__}
    redis_client = Redis.from_url(
        get_settings().redis_url, socket_connect_timeout=1, socket_timeout=1
    )
    try:
        redis_client.ping()
        components["redis"] = {"ready": True}
    except Exception as exc:
        components["redis"] = {"ready": False, "error_type": type(exc).__name__}
    finally:
        cast(_Closable, redis_client).close()
    ready = all(bool(component["ready"]) for component in components.values())
    response = ReadinessResponse(status="ready" if ready else "not_ready", components=components)
    if not ready:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=response.model_dump(mode="json"),
        )
    return response
