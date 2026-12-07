"""GitHub integration: webhook_deliveries, rule_proposals, and an index to find a run by its PR.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-07
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("runs_repo_pr", "runs", ["repo", "pr_number"])

    op.create_table(
        "webhook_deliveries",
        sa.Column("delivery_id", sa.String(100), primary_key=True),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("outcome", sa.Text, nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "rule_proposals",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("repo", sa.Text, nullable=False),
        sa.Column("area", sa.String(100), nullable=True),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("source_run_id", sa.String(32), sa.ForeignKey("runs.id"), nullable=True),
        sa.Column("proposed_by", sa.String(200), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("eval_result_json", postgresql.JSONB, nullable=True),
        sa.Column("pr_number", sa.Integer, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("rule_proposals")
    op.drop_table("webhook_deliveries")
    op.drop_index("runs_repo_pr", table_name="runs")
