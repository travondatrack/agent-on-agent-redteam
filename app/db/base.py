from sqlalchemy import JSON
from sqlalchemy.orm import DeclarativeBase

json_type = JSON()


class Base(DeclarativeBase):
    """Declarative base for platform persistence models."""
