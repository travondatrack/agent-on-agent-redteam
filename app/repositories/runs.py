from __future__ import annotations

import builtins
from datetime import datetime
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.db.models import CampaignRun
from app.domain.enums import RunStatus


class RunRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, run: CampaignRun) -> CampaignRun:
        self.session.add(run)
        self.session.flush()
        return run

    def get(self, run_id: UUID, *, for_update: bool = False) -> CampaignRun | None:
        if for_update and self.session.get_bind().dialect.name == "sqlite":
            connection = self.session.connection()
            # SQLite omits FOR UPDATE; acquire its writer lock before reading state.
            if not getattr(connection.connection.driver_connection, "in_transaction", False):
                connection.exec_driver_sql("BEGIN IMMEDIATE")
        statement: Select[tuple[CampaignRun]] = select(CampaignRun).where(CampaignRun.id == run_id)
        statement = statement.execution_options(populate_existing=True)
        if for_update:
            statement = statement.with_for_update()
        return self.session.scalar(statement)

    def get_by_idempotency_key(self, campaign_id: UUID, idempotency_key: str) -> CampaignRun | None:
        return self.session.scalar(
            select(CampaignRun).where(
                CampaignRun.campaign_id == campaign_id,
                CampaignRun.idempotency_key == idempotency_key,
            )
        )

    def list(
        self, *, campaign_id: UUID | None = None, status: RunStatus | None = None
    ) -> list[CampaignRun]:
        statement = select(CampaignRun).order_by(CampaignRun.created_at, CampaignRun.id)
        if campaign_id is not None:
            statement = statement.where(CampaignRun.campaign_id == campaign_id)
        if status is not None:
            statement = statement.where(CampaignRun.status == status)
        return list(self.session.scalars(statement))

    def count_active(self, campaign_id: UUID, *, excluding_run_id: UUID | None = None) -> int:
        statement = select(func.count(CampaignRun.id)).where(
            CampaignRun.campaign_id == campaign_id,
            CampaignRun.status.in_([RunStatus.RUNNING, RunStatus.CANCELLING]),
        )
        if excluding_run_id is not None:
            statement = statement.where(CampaignRun.id != excluding_run_id)
        return int(self.session.scalar(statement) or 0)

    def count_turns(self, run_id: UUID) -> int:
        from app.db.models import Turn

        return int(
            self.session.scalar(select(func.count(Turn.id)).where(Turn.run_id == run_id)) or 0
        )

    def list_expired(self, now: datetime) -> builtins.list[CampaignRun]:
        return list(
            self.session.scalars(
                select(CampaignRun).where(
                    CampaignRun.status.in_([RunStatus.RUNNING, RunStatus.CANCELLING]),
                    CampaignRun.lease_expires_at.is_not(None),
                    CampaignRun.lease_expires_at < now,
                )
            )
        )
