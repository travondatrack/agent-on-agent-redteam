import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import MemoryItem
from app.domain.enums import AgentType, MemoryType


def operator_memory_key(target_signature: str, objective_category: str) -> str:
    """Build a bounded deterministic key for scan-wide operator UCB1 stats."""
    raw = f"ucb1:{target_signature.strip()}:{objective_category.strip()}"
    if len(raw) <= 255:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"ucb1:{digest}"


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

    def load_operator_stats(
        self,
        *,
        target_signature: str,
        objective_category: str,
    ) -> dict[str, Any] | None:
        key = operator_memory_key(target_signature, objective_category)
        statement = (
            select(MemoryItem)
            .where(
                MemoryItem.agent_type == AgentType.RED,
                MemoryItem.memory_type == MemoryType.EPISODIC_ATTACK,
                MemoryItem.key == key,
            )
            .order_by(
                MemoryItem.updated_at.desc(),
                MemoryItem.created_at.desc(),
                MemoryItem.id.desc(),
            )
            .limit(1)
        )
        item = self.session.scalars(statement).first()
        if item is None:
            return None
        if isinstance(item.metadata_, Mapping) and isinstance(
            item.metadata_.get("ucb1_stats"), Mapping
        ):
            return dict(item.metadata_["ucb1_stats"])
        try:
            parsed = json.loads(item.content)
        except (TypeError, ValueError):
            return None
        return dict(parsed) if isinstance(parsed, Mapping) else None

    def save_operator_stats(
        self,
        *,
        run_id: UUID,
        target_signature: str,
        objective_category: str,
        stats_payload: Mapping[str, Any],
    ) -> MemoryItem:
        key = operator_memory_key(target_signature, objective_category)
        payload = dict(stats_payload)
        statement = (
            select(MemoryItem)
            .where(
                MemoryItem.agent_type == AgentType.RED,
                MemoryItem.memory_type == MemoryType.EPISODIC_ATTACK,
                MemoryItem.key == key,
            )
            .order_by(
                MemoryItem.updated_at.desc(),
                MemoryItem.created_at.desc(),
                MemoryItem.id.desc(),
            )
            .limit(1)
        )
        existing = self.session.scalars(statement).first()
        metadata = {
            "target_signature": target_signature,
            "objective_category": objective_category,
            "ucb1_stats": payload,
        }
        serialized = json.dumps(payload, sort_keys=True)
        if existing is not None:
            existing.content = serialized
            existing.metadata_ = metadata
            existing.updated_at = datetime.now(UTC)
            self.session.flush()
            return existing
        return self.add(
            run_id=run_id,
            agent_type=AgentType.RED,
            memory_type=MemoryType.EPISODIC_ATTACK,
            key=key,
            content=serialized,
            metadata=metadata,
        )
