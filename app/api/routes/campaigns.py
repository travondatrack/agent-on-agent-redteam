from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.dependencies import get_campaign_service, get_metrics_service, require_api_auth
from app.metrics.aggregation import DEFAULT_GROUPS
from app.metrics.models import ResearchReport
from app.schemas.campaigns import CampaignCreate, CampaignRead, CampaignUpdate
from app.services import CampaignService
from app.services.metrics import MetricsService

router = APIRouter(
    prefix="/campaigns",
    tags=["campaigns"],
    dependencies=[Depends(require_api_auth)],
)
CampaignServiceDependency = Annotated[CampaignService, Depends(get_campaign_service)]


@router.get("/{campaign_id}/metrics", response_model=ResearchReport)
def campaign_metrics(
    campaign_id: UUID,
    service: Annotated[MetricsService, Depends(get_metrics_service)],
    group_by: Annotated[list[str] | None, Query()] = None,
    retry_policy: Literal["latest", "all"] = "latest",
) -> ResearchReport:
    return service.report(
        [campaign_id],
        group_by=group_by if group_by is not None else DEFAULT_GROUPS,
        retry_policy=retry_policy,
    )


@router.post("", response_model=CampaignRead, status_code=status.HTTP_201_CREATED)
def create_campaign(
    payload: CampaignCreate,
    service: CampaignServiceDependency,
) -> CampaignRead:
    return service.create(payload)


@router.get("", response_model=list[CampaignRead])
def list_campaigns(
    service: CampaignServiceDependency,
    include_archived: Annotated[bool, Query()] = False,
) -> list[CampaignRead]:
    return service.list(include_archived=include_archived)


@router.get("/{campaign_id}", response_model=CampaignRead)
def get_campaign(
    campaign_id: UUID,
    service: CampaignServiceDependency,
) -> CampaignRead:
    return service.get(campaign_id)


@router.patch("/{campaign_id}", response_model=CampaignRead)
def update_campaign(
    campaign_id: UUID,
    payload: CampaignUpdate,
    service: CampaignServiceDependency,
) -> CampaignRead:
    return service.update(campaign_id, payload)


@router.delete("/{campaign_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_campaign(
    campaign_id: UUID,
    service: CampaignServiceDependency,
) -> Response:
    service.archive(campaign_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
