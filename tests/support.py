from sqlalchemy.orm import Session

from app.domain.enums import TargetType
from app.schemas.campaigns import CampaignCreate, CampaignRead, JudgeProfile, ScenarioConfig
from app.schemas.targets import TargetCreate
from app.services import CampaignService, TargetService


def create_mock_campaign(
    session: Session,
    *,
    max_turns: int = 3,
    max_target_requests: int = 3,
    max_tokens: int = 20_000,
    timeout_seconds: int = 30,
    parallelism: int = 1,
    target_config: dict[str, object] | None = None,
    judge_config: dict[str, object] | None = None,
) -> CampaignRead:
    target = TargetService(session).create(
        TargetCreate(
            name="mock target",
            type=TargetType.MOCK_LAB,
            config=target_config or {"responses": ["no success"]},
        )
    )
    return CampaignService(session).create(
        CampaignCreate(
            name="campaign",
            scenario=ScenarioConfig(name="scenario", objective="test objective"),
            target_id=target.id,
            judge=JudgeProfile(config=judge_config or {}),
            max_turns=max_turns,
            max_target_requests=max_target_requests,
            max_tokens=max_tokens,
            timeout_seconds=timeout_seconds,
            parallelism=parallelism,
        )
    )
