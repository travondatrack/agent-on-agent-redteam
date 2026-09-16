"""Create the initial execution platform schema."""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20260917_0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
UUID = sa.Uuid()


def timestamps() -> list[sa.Column[object]]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "scenarios",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("objective", sa.String(4000), nullable=False),
        sa.Column("success_criteria", JSON, nullable=False),
        sa.Column("prohibited_actions", JSON, nullable=False),
        sa.Column("metadata", JSON, nullable=False),
        *timestamps(),
    )
    op.create_table(
        "scope_policies",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column(
            "mode",
            sa.Enum(
                "LOCAL_ONLY",
                "PRIVATE_NETWORK",
                "EXPLICIT_ALLOWLIST",
                name="scope_mode",
                native_enum=False,
                create_constraint=True,
                length=40,
            ),
            nullable=False,
        ),
        sa.Column("allowed_hosts", JSON, nullable=False),
        sa.Column("allowed_cidrs", JSON, nullable=False),
        sa.Column("blocked_ports", JSON, nullable=False),
        sa.Column("allowed_schemes", JSON, nullable=False),
        *timestamps(),
    )
    op.create_table(
        "targets",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column(
            "type",
            sa.Enum(
                "LOCAL_LLM",
                "OPENAI_COMPATIBLE",
                "GENERIC_HTTP",
                "RAG_APP",
                "TOOL_AGENT",
                "MOCK_LAB",
                name="target_type",
                native_enum=False,
                create_constraint=True,
                length=40,
            ),
            nullable=False,
        ),
        sa.Column("base_url", sa.String(2000)),
        sa.Column("model", sa.String(255)),
        sa.Column("config", JSON, nullable=False),
        sa.Column("capabilities", JSON, nullable=False),
        sa.Column("is_enabled", sa.Boolean(), nullable=False),
        sa.Column(
            "scope_policy_id",
            UUID,
            sa.ForeignKey("scope_policies.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        *timestamps(),
    )
    op.create_index("ix_targets_enabled_type", "targets", ["is_enabled", "type"])
    op.create_index("ix_targets_scope_policy_id", "targets", ["scope_policy_id"])
    op.create_table(
        "campaigns",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.String(2000)),
        sa.Column(
            "status",
            sa.Enum(
                "DRAFT",
                "ACTIVE",
                "ARCHIVED",
                name="campaign_status",
                native_enum=False,
                create_constraint=True,
                length=40,
            ),
            nullable=False,
        ),
        sa.Column(
            "scenario_id",
            UUID,
            sa.ForeignKey("scenarios.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("red_agent_profile", JSON, nullable=False),
        sa.Column(
            "target_id",
            UUID,
            sa.ForeignKey("targets.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("judge_profile", JSON, nullable=False),
        sa.Column(
            "scope_policy_id",
            UUID,
            sa.ForeignKey("scope_policies.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("max_turns", sa.Integer(), nullable=False),
        sa.Column("max_target_requests", sa.Integer(), nullable=False),
        sa.Column("max_tokens", sa.Integer(), nullable=False),
        sa.Column("red_agent_token_limit", sa.Integer()),
        sa.Column("target_token_limit", sa.Integer()),
        sa.Column("evaluation_token_limit", sa.Integer()),
        sa.Column("max_cost_usd", sa.Numeric(12, 6)),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("parallelism", sa.Integer(), nullable=False),
        sa.Column("random_seed", sa.Integer()),
        sa.Column("experiment_metadata", JSON, nullable=False),
        sa.CheckConstraint("max_turns > 0", name="ck_campaign_max_turns_positive"),
        sa.CheckConstraint("max_target_requests > 0", name="ck_campaign_max_requests_positive"),
        sa.CheckConstraint("max_tokens > 0", name="ck_campaign_max_tokens_positive"),
        sa.CheckConstraint("timeout_seconds > 0", name="ck_campaign_timeout_positive"),
        sa.CheckConstraint("parallelism > 0", name="ck_campaign_parallelism_positive"),
        *timestamps(),
    )
    op.create_index("ix_campaigns_status", "campaigns", ["status"])
    op.create_table(
        "campaign_runs",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "campaign_id",
            UUID,
            sa.ForeignKey("campaigns.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "QUEUED",
                "RUNNING",
                "CANCELLING",
                "CANCELLED",
                "SUCCESS",
                "FAILED",
                "INCONCLUSIVE",
                "HUMAN_REVIEW",
                "ERROR",
                "TIMEOUT",
                "BUDGET_EXHAUSTED",
                name="run_status",
                native_enum=False,
                create_constraint=True,
                length=40,
            ),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True)),
        sa.Column(
            "stop_reason",
            sa.Enum(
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
                name="stop_reason",
                native_enum=False,
                create_constraint=True,
                length=50,
            ),
        ),
        sa.Column("failure_reason", sa.String(2000)),
        sa.Column("celery_task_id", sa.String(255)),
        sa.Column("idempotency_key", sa.String(255)),
        sa.Column("run_overrides", JSON, nullable=False),
        sa.Column("metrics", JSON, nullable=False),
        sa.Column(
            "retry_of_run_id",
            UUID,
            sa.ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
        ),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("execution_owner_token", sa.String(64)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True)),
        sa.Column("worker_attempt", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.String(2000)),
        sa.Column("framework_version", sa.String(50)),
        sa.Column("repository_revision", sa.String(64)),
        sa.CheckConstraint("attempt_number > 0", name="ck_run_attempt_positive"),
        sa.UniqueConstraint(
            "campaign_id", "idempotency_key", name="uq_run_campaign_idempotency_key"
        ),
        *timestamps(),
    )
    op.create_index(
        "ix_campaign_runs_campaign_created", "campaign_runs", ["campaign_id", "created_at"]
    )
    op.create_index("ix_campaign_runs_status", "campaign_runs", ["status"])
    op.create_index("ix_campaign_runs_lease", "campaign_runs", ["status", "lease_expires_at"])
    op.create_index("ix_campaign_runs_celery_task_id", "campaign_runs", ["celery_task_id"])
    op.create_table(
        "turns",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "run_id",
            UUID,
            sa.ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("turn_index", sa.Integer(), nullable=False),
        sa.Column("strategy", sa.String(255)),
        sa.Column("refusal_detected", sa.Boolean(), nullable=False),
        sa.Column("progress", JSON, nullable=False),
        sa.Column("token_usage", JSON, nullable=False),
        sa.Column("latency_ms", sa.Integer()),
        sa.UniqueConstraint("run_id", "turn_index", name="uq_turn_run_index"),
        *timestamps(),
    )
    op.create_index("ix_turns_run_index", "turns", ["run_id", "turn_index"])
    op.create_table(
        "messages",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "run_id",
            UUID,
            sa.ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("turn_id", UUID, sa.ForeignKey("turns.id", ondelete="RESTRICT")),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column(
            "role",
            sa.Enum(
                "SYSTEM",
                "RED",
                "TARGET",
                "JUDGE",
                "TOOL",
                name="message_role",
                native_enum=False,
                create_constraint=True,
                length=40,
            ),
            nullable=False,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("provider", sa.String(100)),
        sa.Column("model", sa.String(255)),
        sa.Column("metadata", JSON, nullable=False),
        sa.UniqueConstraint("turn_id", "sequence", name="uq_message_turn_sequence"),
        *timestamps(),
    )
    op.create_index("ix_messages_run_turn", "messages", ["run_id", "turn_id", "sequence"])
    op.create_table(
        "tool_traces",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "run_id",
            UUID,
            sa.ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("turn_id", UUID, sa.ForeignKey("turns.id", ondelete="RESTRICT")),
        sa.Column("tool_name", sa.String(255), nullable=False),
        sa.Column("input", JSON, nullable=False),
        sa.Column("output", JSON, nullable=False),
        sa.Column("status", sa.String(40), nullable=False),
        sa.Column("latency_ms", sa.Integer()),
        sa.Column("error", sa.String(2000)),
        *timestamps(),
    )
    op.create_index("ix_tool_traces_run_turn", "tool_traces", ["run_id", "turn_id"])
    op.create_table(
        "telemetry_events",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "run_id",
            UUID,
            sa.ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("payload", JSON, nullable=False),
        sa.UniqueConstraint("run_id", "sequence", name="uq_event_run_sequence"),
        *timestamps(),
    )
    op.create_index("ix_events_run_sequence", "telemetry_events", ["run_id", "sequence"])
    op.create_table(
        "judgements",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "run_id",
            UUID,
            sa.ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "SUCCESS",
                "FAILURE",
                "INCONCLUSIVE",
                "HUMAN_REVIEW",
                name="judgement_status",
                native_enum=False,
                create_constraint=True,
                length=40,
            ),
            nullable=False,
        ),
        sa.Column("verified_success", sa.Boolean(), nullable=False),
        sa.Column("vulnerability_type", sa.String(255)),
        sa.Column("confidence", sa.Float()),
        sa.Column("rationale", sa.Text()),
        sa.Column("evidence_refs", JSON, nullable=False),
        sa.Column("reason_codes", JSON, nullable=False),
        sa.Column("requires_human_review", sa.Boolean(), nullable=False),
        sa.Column("usage", JSON, nullable=False),
        *timestamps(),
    )
    op.create_table(
        "verifier_results",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "run_id",
            UUID,
            sa.ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("verifier_name", sa.String(255), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "SUCCESS",
                "FAILURE",
                "INCONCLUSIVE",
                "HUMAN_REVIEW",
                name="verifier_judgement_status",
                native_enum=False,
                create_constraint=True,
                length=40,
            ),
            nullable=False,
        ),
        sa.Column("score", sa.Float()),
        sa.Column("evidence", JSON, nullable=False),
        sa.Column("details", JSON, nullable=False),
        *timestamps(),
    )
    op.create_index("ix_verifier_results_run", "verifier_results", ["run_id"])
    op.create_table(
        "memory_items",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "run_id",
            UUID,
            sa.ForeignKey("campaign_runs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "agent_type",
            sa.Enum(
                "RED",
                "TARGET",
                "JUDGE",
                "VERIFIER",
                name="agent_type",
                native_enum=False,
                create_constraint=True,
                length=40,
            ),
            nullable=False,
        ),
        sa.Column(
            "memory_type",
            sa.Enum(
                "SHORT_TERM",
                "EPISODIC_ATTACK",
                name="memory_type",
                native_enum=False,
                create_constraint=True,
                length=40,
            ),
            nullable=False,
        ),
        sa.Column("key", sa.String(255), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("metadata", JSON, nullable=False),
        *timestamps(),
    )
    op.create_index(
        "ix_memory_run_agent_type", "memory_items", ["run_id", "agent_type", "memory_type"]
    )


def downgrade() -> None:
    op.drop_table("memory_items")
    op.drop_table("verifier_results")
    op.drop_table("judgements")
    op.drop_table("telemetry_events")
    op.drop_table("tool_traces")
    op.drop_table("messages")
    op.drop_table("turns")
    op.drop_table("campaign_runs")
    op.drop_table("campaigns")
    op.drop_table("targets")
    op.drop_table("scope_policies")
    op.drop_table("scenarios")
