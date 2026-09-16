from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Campaign, Scenario


class ScenarioRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, scenario: Scenario) -> Scenario:
        self.session.add(scenario)
        self.session.flush()
        return scenario

    def get(self, scenario_id: UUID) -> Scenario | None:
        return self.session.get(Scenario, scenario_id)


class CampaignRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, campaign: Campaign) -> Campaign:
        self.session.add(campaign)
        self.session.flush()
        return campaign

    def get(self, campaign_id: UUID, *, for_update: bool = False) -> Campaign | None:
        statement = (
            select(Campaign)
            .where(Campaign.id == campaign_id)
            .execution_options(populate_existing=True)
        )
        if for_update:
            statement = statement.with_for_update()
        return self.session.scalar(statement)

    def list(self, *, include_archived: bool = False) -> list[Campaign]:
        from app.domain.enums import CampaignStatus

        statement = select(Campaign).order_by(Campaign.created_at, Campaign.id)
        if not include_archived:
            statement = statement.where(Campaign.status != CampaignStatus.ARCHIVED)
        return list(self.session.scalars(statement))
