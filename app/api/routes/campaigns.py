from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.dependencies import get_campaign_service
from app.schemas.campaigns import CampaignCreate, CampaignRead, CampaignUpdate
from app.services import CampaignService

router = APIRouter(prefix="/campaigns", tags=["campaigns"])
CampaignServiceDependency = Annotated[CampaignService, Depends(get_campaign_service)]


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
