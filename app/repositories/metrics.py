from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import CampaignRun, Judgement, Message, TelemetryEvent, Turn
from app.metrics.extraction import extract
from app.metrics.models import RunSample


class MetricsRepository:
    """Bulk read of existing rows; no metric tables or duplicate persistence."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def samples(self, campaign_ids: Sequence[UUID]) -> list[RunSample]:
        if not campaign_ids:
            return []
        runs = list(
            self.session.scalars(
                select(CampaignRun)
                .where(CampaignRun.campaign_id.in_(campaign_ids))
                .order_by(CampaignRun.id)
            )
        )
        ids = [run.id for run in runs]
        if not ids:
            return []
        judgements = {
            item.run_id: item
            for item in self.session.scalars(select(Judgement).where(Judgement.run_id.in_(ids)))
        }
        turns: dict[UUID, list[Turn]] = defaultdict(list)
        messages: dict[UUID, list[Message]] = defaultdict(list)
        events: dict[UUID, list[TelemetryEvent]] = defaultdict(list)
        for turn in self.session.scalars(select(Turn).where(Turn.run_id.in_(ids))):
            turns[turn.run_id].append(turn)
        for message in self.session.scalars(select(Message).where(Message.run_id.in_(ids))):
            messages[message.run_id].append(message)
        for event in self.session.scalars(
            select(TelemetryEvent).where(TelemetryEvent.run_id.in_(ids))
        ):
            events[event.run_id].append(event)
        return [
            extract(run, judgements.get(run.id), turns[run.id], messages[run.id], events[run.id])
            for run in runs
        ]
