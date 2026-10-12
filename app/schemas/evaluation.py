from pydantic import Field

from app.schemas.common import ApiModel


class JudgeProviderRead(ApiModel):
    id: str
    mode: str
    description: str
    consumed_config_fields: list[str]


class VerifierCapabilityRead(ApiModel):
    id: str
    vulnerability_classes: list[str]
    required_evidence_types: list[str]
    ground_truth_key: str
    applicability: str


class EvaluationCapabilitiesRead(ApiModel):
    schema_version: str = "evaluation-capabilities.v1"
    default_provider: str
    providers: list[JudgeProviderRead]
    model_assisted_available: bool = False
    human_review_submission_available: bool = False
    rejudging_available: bool = False
    verifiers: list[VerifierCapabilityRead]
    inactive_profile_fields: list[str]
    limitations: list[str] = Field(default_factory=list)
