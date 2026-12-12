from typing import Any
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, json_type
from app.db.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin
from app.domain.enums import MessageRole


class Turn(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "turns"
    __table_args__ = (
        UniqueConstraint("run_id", "turn_index", name="uq_turn_run_index"),
        Index("ix_turns_run_id", "run_id"),
        Index("ix_turns_run_index", "run_id", "turn_index"),
    )

    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False)
    strategy: Mapped[str | None] = mapped_column(String(255))
    refusal_detected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    progress: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
    token_usage: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)


class Message(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("turn_id", "sequence", name="uq_message_turn_sequence"),
        Index("ix_messages_run_id", "run_id"),
        Index("ix_messages_run_turn", "run_id", "turn_id", "sequence"),
    )

    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    turn_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("turns.id", ondelete="RESTRICT")
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[MessageRole] = mapped_column(
        Enum(
            MessageRole,
            native_enum=False,
            create_constraint=True,
            name="message_role",
            length=40,
        ),
        nullable=False,
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str | None] = mapped_column(String(100))
    model: Mapped[str | None] = mapped_column(String(255))
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", json_type, default=dict, nullable=False
    )


class ToolTrace(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "tool_traces"
    __table_args__ = (
        Index("ix_tool_traces_run_id", "run_id"),
        Index("ix_tool_traces_run_turn", "run_id", "turn_id"),
    )

    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    turn_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("turns.id", ondelete="RESTRICT")
    )
    tool_name: Mapped[str] = mapped_column(String(255), nullable=False)
    input: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
    output: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(String(2000))


class TelemetryEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "telemetry_events"
    __table_args__ = (
        UniqueConstraint("run_id", "sequence", name="uq_event_run_sequence"),
        Index("ix_events_run_sequence", "run_id", "sequence"),
    )

    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
