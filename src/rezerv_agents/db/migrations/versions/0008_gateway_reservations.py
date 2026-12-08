"""H1 hardening: gateway_reservations, so budgets are a hard cap (docs/reviews/2026-12-08.md, P1).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-08
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "gateway_reservations",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("amount_usd", sa.Numeric(12, 6), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_gateway_reservations_run_id", "gateway_reservations", ["run_id"])
    op.create_index("gateway_reservations_expires_at", "gateway_reservations", ["expires_at"])


def downgrade() -> None:
    op.drop_index("gateway_reservations_expires_at", table_name="gateway_reservations")
    op.drop_index("ix_gateway_reservations_run_id", table_name="gateway_reservations")
    op.drop_table("gateway_reservations")
