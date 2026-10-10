from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import get_target_service, require_api_auth
from app.core.config import get_settings
from app.schemas.targets import (
    ScopeValidationResponse,
    TargetCreate,
    TargetHealthResponse,
    TargetRead,
    TargetUpdate,
)
from app.services import TargetService

router = APIRouter(
    prefix="/targets",
    tags=["targets"],
    dependencies=[Depends(require_api_auth)],
)
TargetServiceDependency = Annotated[TargetService, Depends(get_target_service)]


@router.post("", response_model=TargetRead, status_code=status.HTTP_201_CREATED)
def create_target(payload: TargetCreate, service: TargetServiceDependency) -> TargetRead:
    return service.create(payload)


@router.get("", response_model=list[TargetRead])
def list_targets(
    service: TargetServiceDependency,
    include_disabled: Annotated[bool, Query()] = False,
) -> list[TargetRead]:
    return service.list(include_disabled=include_disabled)


@router.get("/{target_id}", response_model=TargetRead)
def get_target(target_id: UUID, service: TargetServiceDependency) -> TargetRead:
    return service.get(target_id)


@router.patch("/{target_id}", response_model=TargetRead)
def update_target(
    target_id: UUID,
    payload: TargetUpdate,
    service: TargetServiceDependency,
) -> TargetRead:
    return service.update(target_id, payload)


@router.post("/{target_id}/validate-scope", response_model=ScopeValidationResponse)
def validate_target_scope(
    target_id: UUID, service: TargetServiceDependency
) -> ScopeValidationResponse:
    return service.validate_scope(target_id)


@router.post("/{target_id}/probe-health", response_model=TargetHealthResponse)
def probe_target_health(target_id: UUID, service: TargetServiceDependency) -> TargetHealthResponse:
    return service.probe_health(
        target_id,
        timeout_seconds=get_settings().target_probe_timeout_seconds,
    )
