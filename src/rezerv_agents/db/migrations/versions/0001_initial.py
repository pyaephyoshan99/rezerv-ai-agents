"""Initial schema: runs, run_events (append-only), stage_results, plans, settings, jobs.

Revision ID: 0001
Revises:
Create Date: 2026-12-07
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

STATES = (
    "RECEIVED", "INTAKE", "CONTEXT", "PLANNING", "AWAITING_APPROVAL", "APPROVED", "TESTING", "CODING",
    "REVIEWING", "PR_OPEN", "DONE", "NEEDS_HUMAN", "MANUAL_ONLY", "FAILED", "CANCELLED",
)  # fmt: skip


def _ts(name: str, *, nullable: bool = False, default: bool = True) -> sa.Column[datetime]:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=sa.func.now() if default else None,
    )


def upgrade() -> None:
    op.create_table(
        "runs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("number", sa.Integer, nullable=False, unique=True),
        sa.Column("asana_task_gid", sa.String(64)),
        sa.Column("repo", sa.Text, nullable=False),
        sa.Column("task_type", sa.String(16), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("task_json", JSONB, nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("branch", sa.String(200)),
        sa.Column("base_sha", sa.String(64)),
        sa.Column("workspace", sa.Text),
        sa.Column("pr_number", sa.Integer),
        sa.Column("risk", sa.String(16)),
        sa.Column("created_by", sa.String(200), nullable=False),
        _ts("created_at"),
        _ts("updated_at"),
        sa.CheckConstraint("state IN (" + ", ".join(f"'{s}'" for s in STATES) + ")", name="runs_state_valid"),
    )
    op.create_table(
        "run_events",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("from_state", sa.String(32)),
        sa.Column("to_state", sa.String(32), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        _ts("created_at"),
    )
    op.create_index("ix_run_events_run_id", "run_events", ["run_id"])
    op.execute(
        """
        CREATE FUNCTION run_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'run_events is append-only';
        END
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER run_events_append_only
        BEFORE UPDATE OR DELETE ON run_events
        FOR EACH ROW EXECUTE FUNCTION run_events_append_only();
        """
    )
    op.create_table(
        "stage_results",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("output_json", JSONB),
        sa.Column("ground_truth_json", JSONB),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=False),
        sa.Column("turns", sa.Integer, nullable=False),
        sa.Column("usage_json", JSONB),
        _ts("started_at", default=False),
        _ts("finished_at"),
    )
    op.create_index("ix_stage_results_run_id", "stage_results", ["run_id"])
    op.create_table(
        "plans",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("plan_json", JSONB, nullable=False),
        sa.Column("feedback", sa.Text),
        sa.Column("approved_by", sa.String(200)),
        _ts("approved_at", nullable=True, default=False),
        _ts("created_at"),
        sa.UniqueConstraint("run_id", "version", name="plans_run_version_unique"),
    )
    op.create_index("ix_plans_run_id", "plans", ["run_id"])
    op.create_table(
        "settings",
        sa.Column("key", sa.String(100), primary_key=True),
        sa.Column("value", JSONB, nullable=False),
        _ts("updated_at"),
    )
    op.create_table(
        "jobs",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        _ts("run_after"),
        _ts("locked_at", nullable=True, default=False),
        sa.Column("locked_by", sa.String(200)),
        sa.Column("last_error", sa.Text),
        _ts("created_at"),
        _ts("finished_at", nullable=True, default=False),
        sa.CheckConstraint("status IN ('queued', 'running', 'done', 'failed')", name="jobs_status_valid"),
    )
    op.create_index("jobs_queue", "jobs", ["status", "run_after", "id"])
    op.create_index(
        "jobs_one_active_per_run",
        "jobs",
        ["run_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )


def downgrade() -> None:
    op.drop_table("jobs")
    op.drop_table("settings")
    op.drop_table("plans")
    op.drop_table("stage_results")
    op.execute("DROP TRIGGER run_events_append_only ON run_events")
    op.execute("DROP FUNCTION run_events_append_only()")
    op.drop_table("run_events")
    op.drop_table("runs")
