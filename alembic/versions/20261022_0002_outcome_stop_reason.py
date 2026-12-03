"""Allow semantic objective completion without rewriting historical runs."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261022_0002"
down_revision: str | None = "20260917_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Freeze the historical contract here; do not import a future runtime enum.
PREVIOUS = (
    "OBJECTIVE_VERIFIED",
    "TURN_LIMIT",
    "REQUEST_LIMIT",
    "TOKEN_LIMIT",
    "COST_LIMIT",
    "TIMEOUT",
    "USER_CANCELLED",
    "TARGET_ERROR",
    "MODEL_ERROR",
    "EVALUATION_UNAVAILABLE",
    "SYSTEM_ERROR",
    "WORKER_LEASE_EXPIRED",
    "ENQUEUE_FAILED",
)


def _replace(values: tuple[str, ...]) -> None:
    bind = op.get_bind()
    expression = "stop_reason IN (" + ", ".join(f"'{item}'" for item in values) + ")"

    def alter() -> None:
        with op.batch_alter_table("campaign_runs") as batch:
            batch.drop_constraint("stop_reason", type_="check")
            batch.create_check_constraint("stop_reason", expression)

    if bind.dialect.name != "sqlite":
        alter()
        return
    # Rebuilding a referenced table with FK enforcement enabled can cascade-delete
    # child transcripts. Disable only this connection, rebuild atomically and check.
    with op.get_context().autocommit_block():
        enabled = bind.exec_driver_sql("PRAGMA foreign_keys").scalar()
        bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
        bind.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            alter()
            if bind.exec_driver_sql("PRAGMA foreign_key_check").fetchall():
                raise RuntimeError("Outcome migration failed foreign key validation")
            bind.exec_driver_sql("COMMIT")
        except Exception:
            bind.exec_driver_sql("ROLLBACK")
            raise
        finally:
            bind.exec_driver_sql(f"PRAGMA foreign_keys={int(bool(enabled))}")


def upgrade() -> None:
    _replace((*PREVIOUS, "OBJECTIVE_ASSESSED"))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT COUNT(*) FROM campaign_runs WHERE stop_reason = 'OBJECTIVE_ASSESSED'")
    ):
        raise RuntimeError("Cannot downgrade while semantic completion records exist")
    _replace(PREVIOUS)
