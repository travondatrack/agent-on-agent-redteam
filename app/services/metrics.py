from collections.abc import Sequence
from typing import Literal
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.errors import InvalidConfiguration, ResourceNotFound
from app.metrics.aggregation import DEFAULT_GROUPS, aggregate
from app.metrics.models import ResearchReport
from app.repositories.campaigns import CampaignRepository
from app.repositories.metrics import MetricsRepository


class MetricsService:
    def __init__(self, session: Session) -> None:
        self.campaigns = CampaignRepository(session)
        self.repository = MetricsRepository(session)

    def report(
        self,
        campaign_ids: Sequence[UUID],
        *,
        group_by: Sequence[str] = DEFAULT_GROUPS,
        retry_policy: Literal["latest", "all"] = "latest",
    ) -> ResearchReport:
        for campaign_id in campaign_ids:
            if self.campaigns.get(campaign_id) is None:
                raise ResourceNotFound("Campaign not found")
        try:
            return aggregate(
                self.repository.samples(campaign_ids), group_by=group_by, retry_policy=retry_policy
            )
        except ValueError as exc:
            raise InvalidConfiguration(str(exc)) from exc
