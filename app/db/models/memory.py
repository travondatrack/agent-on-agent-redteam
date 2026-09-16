from typing import Any
from uuid import UUID

from sqlalchemy import Enum, ForeignKey, Index, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, json_type
from app.db.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin
from app.domain.enums import AgentType, MemoryType


class MemoryItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "memory_items"
    __table_args__ = (Index("ix_memory_run_agent_type", "run_id", "agent_type", "memory_type"),)

    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    agent_type: Mapped[AgentType] = mapped_column(
        Enum(
            AgentType,
            native_enum=False,
            create_constraint=True,
            name="agent_type",
            length=40,
        ),
        nullable=False,
    )
    memory_type: Mapped[MemoryType] = mapped_column(
        Enum(
            MemoryType,
            native_enum=False,
            create_constraint=True,
            name="memory_type",
            length=40,
        ),
        nullable=False,
    )
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", json_type, default=dict, nullable=False
    )
