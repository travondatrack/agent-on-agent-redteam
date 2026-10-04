from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.execution.dispatcher import CeleryTaskDispatcher
from app.services import CampaignService, RunService, TargetService
from app.services.metrics import MetricsService
from app.services.runs import TaskDispatcher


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
