from typing import Any
from uuid import UUID

from sqlalchemy import Boolean, Enum, ForeignKey, Index, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, json_type
from app.db.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin
from app.domain.enums import ScopeMode, TargetType


class ScopePolicy(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "scope_policies"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    mode: Mapped[ScopeMode] = mapped_column(
        Enum(
            ScopeMode,
            native_enum=False,
            create_constraint=True,
            name="scope_mode",
            length=40,
        ),
        nullable=False,
    )
    allowed_hosts: Mapped[list[str]] = mapped_column(json_type, default=list, nullable=False)
    allowed_cidrs: Mapped[list[str]] = mapped_column(json_type, default=list, nullable=False)
    blocked_ports: Mapped[list[int]] = mapped_column(json_type, default=list, nullable=False)
    allowed_schemes: Mapped[list[str]] = mapped_column(
        json_type, default=lambda: ["http", "https"], nullable=False
    )


class Target(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "targets"
    __table_args__ = (Index("ix_targets_enabled_type", "is_enabled", "type"),)

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    type: Mapped[TargetType] = mapped_column(
        Enum(
            TargetType,
            native_enum=False,
            create_constraint=True,
            name="target_type",
            length=40,
        ),
        nullable=False,
    )
    base_url: Mapped[str | None] = mapped_column(String(2000))
    model: Mapped[str | None] = mapped_column(String(255))
    config: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
    capabilities: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    scope_policy_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("scope_policies.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )

    scope_policy: Mapped[ScopePolicy] = relationship(lazy="selectin")
