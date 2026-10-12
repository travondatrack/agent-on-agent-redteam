from fastapi import APIRouter, Depends

from app.api.dependencies import require_api_auth
from app.schemas.evaluation import EvaluationCapabilitiesRead
from app.services.evaluation import evaluation_capabilities

router = APIRouter(tags=["evaluation"], dependencies=[Depends(require_api_auth)])


@router.get("/evaluation/capabilities", response_model=EvaluationCapabilitiesRead)
def get_evaluation_capabilities() -> EvaluationCapabilitiesRead:
    return evaluation_capabilities()
