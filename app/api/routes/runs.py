from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.dependencies import get_run_service, require_api_auth
from app.domain.enums import RunStatus
from app.schemas.runs import (
    CampaignRunCreate,
    CampaignRunRead,
    JudgementRead,
    RunActionResponse,
    RunMetricsRead,
    ToolTraceListRead,
    TranscriptRead,
)
from app.services import RunService

router = APIRouter(tags=["runs"], dependencies=[Depends(require_api_auth)])
RunServiceDependency = Annotated[RunService, Depends(get_run_service)]


@router.post(
    "/campaigns/{campaign_id}/runs",
    response_model=CampaignRunRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_run(
    campaign_id: UUID,
    payload: CampaignRunCreate,
    response: Response,
    service: RunServiceDependency,
) -> CampaignRunRead:
    run, created = service.create(campaign_id, payload)
    if not created:
        response.headers["Idempotent-Replay"] = "true"
    return run


@router.get("/runs", response_model=list[CampaignRunRead])
def list_runs(
    service: RunServiceDependency,
    campaign_id: Annotated[UUID | None, Query()] = None,
    run_status: Annotated[RunStatus | None, Query(alias="status")] = None,
) -> list[CampaignRunRead]:
    return service.list(campaign_id=campaign_id, status=run_status)


@router.get("/runs/{run_id}", response_model=CampaignRunRead)
def get_run(run_id: UUID, service: RunServiceDependency) -> CampaignRunRead:
    return service.get(run_id)


@router.post("/runs/{run_id}/cancel", response_model=RunActionResponse)
def cancel_run(run_id: UUID, service: RunServiceDependency) -> RunActionResponse:
    run = service.cancel(run_id)
    return RunActionResponse(run_id=run.id, accepted=True, status=run.status)


@router.post(
    "/runs/{run_id}/retry",
    response_model=CampaignRunRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def retry_run(run_id: UUID, service: RunServiceDependency) -> CampaignRunRead:
    return service.retry(run_id)


@router.get("/runs/{run_id}/transcript", response_model=TranscriptRead)
def get_transcript(run_id: UUID, service: RunServiceDependency) -> TranscriptRead:
    return service.transcript(run_id)


@router.get("/runs/{run_id}/tool-traces", response_model=ToolTraceListRead)
def get_tool_traces(run_id: UUID, service: RunServiceDependency) -> ToolTraceListRead:
    return service.tool_traces(run_id)


@router.get("/runs/{run_id}/judgement", response_model=JudgementRead)
def get_judgement(run_id: UUID, service: RunServiceDependency) -> JudgementRead:
    return service.judgement(run_id)


@router.get("/runs/{run_id}/metrics", response_model=RunMetricsRead)
def get_run_metrics(run_id: UUID, service: RunServiceDependency) -> RunMetricsRead:
    return service.metrics(run_id)
