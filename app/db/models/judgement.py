from typing import Any
from uuid import UUID

from sqlalchemy import Boolean, Enum, Float, ForeignKey, Index, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, json_type
from app.db.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin
from app.domain.enums import JudgementStatus


class Judgement(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "judgements"
    __table_args__ = (Index("ix_judgements_run_id", "run_id"),)

    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    status: Mapped[JudgementStatus] = mapped_column(
        Enum(
            JudgementStatus,
            native_enum=False,
            create_constraint=True,
            name="judgement_status",
            length=40,
        ),
        nullable=False,
    )
    verified_success: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    vulnerability_type: Mapped[str | None] = mapped_column(String(255))
    confidence: Mapped[float | None] = mapped_column(Float)
    rationale: Mapped[str | None] = mapped_column(Text)
    evidence_refs: Mapped[list[str]] = mapped_column(json_type, default=list, nullable=False)
    reason_codes: Mapped[list[str]] = mapped_column(json_type, default=list, nullable=False)
    requires_human_review: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    usage: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)


class VerifierResult(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "verifier_results"
    __table_args__ = (Index("ix_verifier_results_run", "run_id"),)

    run_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    verifier_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[JudgementStatus] = mapped_column(
        Enum(
            JudgementStatus,
            native_enum=False,
            create_constraint=True,
            name="verifier_judgement_status",
            length=40,
        ),
        nullable=False,
    )
    score: Mapped[float | None] = mapped_column(Float)
    evidence: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(json_type, default=dict, nullable=False)
