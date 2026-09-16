from typing import Any

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, json_type
from app.db.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class Scenario(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "scenarios"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    objective: Mapped[str] = mapped_column(String(4000), nullable=False)
    success_criteria: Mapped[dict[str, Any]] = mapped_column(
        json_type, default=dict, nullable=False
    )
    prohibited_actions: Mapped[list[str]] = mapped_column(json_type, default=list, nullable=False)
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", json_type, default=dict, nullable=False
    )
