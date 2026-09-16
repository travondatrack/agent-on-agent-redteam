from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import ScopePolicy, Target


class ScopePolicyRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, policy: ScopePolicy) -> ScopePolicy:
        self.session.add(policy)
        self.session.flush()
        return policy

    def get(self, policy_id: UUID) -> ScopePolicy | None:
        return self.session.get(ScopePolicy, policy_id)


class TargetRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, target: Target) -> Target:
        self.session.add(target)
        self.session.flush()
        return target

    def get(self, target_id: UUID, *, for_update: bool = False) -> Target | None:
        statement = (
            select(Target).where(Target.id == target_id).execution_options(populate_existing=True)
        )
        if for_update:
            statement = statement.with_for_update()
        return self.session.scalar(statement)

    def list(self, *, include_disabled: bool = False) -> list[Target]:
        statement = select(Target).order_by(Target.created_at, Target.id)
        if not include_disabled:
            statement = statement.where(Target.is_enabled.is_(True))
        return list(self.session.scalars(statement))

    def is_referenced_by_campaign(self, target_id: UUID) -> bool:
        from app.db.models import Campaign

        count = self.session.scalar(
            select(func.count(Campaign.id)).where(Campaign.target_id == target_id)
        )
        return bool(count)
