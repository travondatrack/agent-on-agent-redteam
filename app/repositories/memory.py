from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import MemoryItem
from app.domain.enums import AgentType, MemoryType


class MemoryRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(
        self,
        *,
        run_id: UUID,
        agent_type: AgentType,
        memory_type: MemoryType,
        key: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryItem:
        item = MemoryItem(
            run_id=run_id,
            agent_type=agent_type,
            memory_type=memory_type,
            key=key,
            content=content,
            metadata_=metadata or {},
        )
        self.session.add(item)
        self.session.flush()
        return item

    def list(
        self,
        run_id: UUID,
        *,
        agent_type: AgentType | None = None,
        memory_type: MemoryType | None = None,
    ) -> list[MemoryItem]:
        statement = (
            select(MemoryItem)
            .where(MemoryItem.run_id == run_id)
            .order_by(MemoryItem.created_at, MemoryItem.id)
        )
        if agent_type is not None:
            statement = statement.where(MemoryItem.agent_type == agent_type)
        if memory_type is not None:
            statement = statement.where(MemoryItem.memory_type == memory_type)
        return list(self.session.scalars(statement))
