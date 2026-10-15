import secrets
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AuthenticationRequired
from app.db.session import get_db
from app.execution.dispatcher import CeleryTaskDispatcher
from app.services import CampaignService, RunService, TargetService
from app.services.metrics import MetricsService
from app.services.runs import TaskDispatcher

_bearer_scheme = HTTPBearer(auto_error=False)


def require_api_auth(
    settings: Annotated[Settings, Depends(get_settings)],
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Security(_bearer_scheme),
    ] = None,
) -> None:
    if settings.app_env.casefold() in {"local", "test"}:
        return
    assert settings.api_auth_token is not None
    expected = settings.api_auth_token.get_secret_value()
    if (
        credentials is None
        or credentials.scheme.casefold() != "bearer"
        or not secrets.compare_digest(credentials.credentials.encode(), expected.encode())
    ):
        raise AuthenticationRequired("Valid server authentication is required")


def get_metrics_service(session: Annotated[Session, Depends(get_db)]) -> MetricsService:
    return MetricsService(session)


@lru_cache
def get_dispatcher() -> TaskDispatcher:
    return CeleryTaskDispatcher()


def get_target_service(session: Annotated[Session, Depends(get_db)]) -> TargetService:
    return TargetService(session)


def get_campaign_service(session: Annotated[Session, Depends(get_db)]) -> CampaignService:
    return CampaignService(session)


def get_run_service(
    session: Annotated[Session, Depends(get_db)],
    dispatcher: Annotated[TaskDispatcher, Depends(get_dispatcher)],
) -> RunService:
    return RunService(session, dispatcher)
