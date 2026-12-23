from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, json_type
from app.db.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin
from app.domain.enums import CampaignStatus, RunStatus, StopReason


class Campaign(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "campaigns"
    __table_args__ = (
        CheckConstraint("max_turns > 0", name="ck_campaign_max_turns_positive"),
        CheckConstraint("max_target_requests > 0", name="ck_campaign_max_requests_positive"),
        CheckConstraint("max_tokens > 0", name="ck_campaign_max_tokens_positive"),
        CheckConstraint("timeout_seconds > 0", name="ck_campaign_timeout_positive"),
        CheckConstraint("parallelism > 0", name="ck_campaign_parallelism_positive"),
        Index("ix_campaigns_status", "status"),
    )

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(String(2000))
    status: Mapped[CampaignStatus] = mapped_column(
        Enum(
            CampaignStatus,
            native_enum=False,
            create_constraint=True,
            name="campaign_status",
            length=40,
        ),
        default=CampaignStatus.DRAFT,
        nullable=False,
    )
    scenario_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("scenarios.id", ondelete="RESTRICT"), nullable=False
    )
    red_agent_profile: Mapped[dict[str, Any]] = mapped_column(
        json_type, default=dict, nullable=False
    )
    target_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("targets.id", ondelete="RESTRICT"), nullable=False
    )
    judge_profile: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
    scope_policy_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("scope_policies.id", ondelete="RESTRICT"),
        nullable=False,
    )
    max_turns: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    max_target_requests: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    max_tokens: Mapped[int] = mapped_column(Integer, default=20_000, nullable=False)
    red_agent_token_limit: Mapped[int | None] = mapped_column(Integer)
    target_token_limit: Mapped[int | None] = mapped_column(Integer)
    evaluation_token_limit: Mapped[int | None] = mapped_column(Integer)
    max_cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=900, nullable=False)
    parallelism: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    random_seed: Mapped[int | None] = mapped_column(Integer)
    experiment_metadata: Mapped[dict[str, Any]] = mapped_column(
        json_type, default=dict, nullable=False
    )

    scenario: Mapped["Scenario"] = relationship(lazy="selectin")
    target: Mapped["Target"] = relationship(lazy="selectin")
    scope_policy: Mapped["ScopePolicy"] = relationship(lazy="selectin")
    runs: Mapped[list["CampaignRun"]] = relationship(back_populates="campaign")


class CampaignRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "campaign_runs"
    __table_args__ = (
        UniqueConstraint("campaign_id", "idempotency_key", name="uq_run_campaign_idempotency_key"),
        CheckConstraint("attempt_number > 0", name="ck_run_attempt_positive"),
        Index("ix_campaign_runs_campaign_created", "campaign_id", "created_at"),
        Index("ix_campaign_runs_created_at", "created_at"),
        Index("ix_campaign_runs_status", "status"),
        Index("ix_campaign_runs_lease", "status", "lease_expires_at"),
    )

    campaign_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("campaigns.id", ondelete="RESTRICT"),
        nullable=False,
    )
    status: Mapped[RunStatus] = mapped_column(
        Enum(
            RunStatus,
            native_enum=False,
            create_constraint=True,
            name="run_status",
            length=40,
        ),
        default=RunStatus.QUEUED,
        nullable=False,
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stop_reason: Mapped[StopReason | None] = mapped_column(
        Enum(
            StopReason,
            native_enum=False,
            create_constraint=True,
            name="stop_reason",
            length=50,
        )
    )
    failure_reason: Mapped[str | None] = mapped_column(String(2000))
    celery_task_id: Mapped[str | None] = mapped_column(String(255), index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(255))
    run_overrides: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
    metrics: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
    retry_of_run_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("campaign_runs.id", ondelete="RESTRICT")
    )
    attempt_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    execution_owner_token: Mapped[str | None] = mapped_column(String(64))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    worker_attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(2000))
    framework_version: Mapped[str | None] = mapped_column(String(50))
    repository_revision: Mapped[str | None] = mapped_column(String(64))

    campaign: Mapped[Campaign] = relationship(back_populates="runs", lazy="selectin")
    retry_of_run: Mapped["CampaignRun | None"] = relationship(
        remote_side="CampaignRun.id", lazy="selectin"
    )


from app.db.models.scenario import Scenario  # noqa: E402
from app.db.models.target import ScopePolicy, Target  # noqa: E402
