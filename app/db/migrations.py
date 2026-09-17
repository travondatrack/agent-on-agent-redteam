from alembic.config import Config


def set_alembic_database_url(config: Config, database_url: str) -> None:
    """Set a database URL without losing percent-encoded URL components."""
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
