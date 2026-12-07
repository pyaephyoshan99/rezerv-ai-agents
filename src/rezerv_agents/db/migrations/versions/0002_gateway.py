"""LLM gateway: run_tokens and llm_calls.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-07
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _ts(name: str, *, nullable: bool = False, default: bool = True) -> sa.Column[datetime]:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=sa.func.now() if default else None,
    )


def _money(name: str) -> sa.Column[float]:
    return sa.Column(name, sa.Numeric(12, 6, asdecimal=False), nullable=False)


def _count(name: str) -> sa.Column[int]:
    return sa.Column(name, sa.Integer, nullable=False)


def upgrade() -> None:
    op.create_table(
        "run_tokens",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("job_id", sa.BigInteger, sa.ForeignKey("jobs.id"), nullable=True),
        sa.Column("stage", sa.String(32), nullable=False),
        _money("run_limit_usd"),
        sa.Column("refusal", sa.Text, nullable=True),
        _ts("created_at"),
        _ts("revoked_at", nullable=True, default=False),
    )
    op.create_index("ix_run_tokens_run_id", "run_tokens", ["run_id"])

    op.create_table(
        "llm_calls",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        _count("status_code"),
        _count("input_tokens"),
        _count("cache_read_tokens"),
        _count("cache_write_tokens"),
        _count("cache_write_1h_tokens"),
        _count("output_tokens"),
        _money("cost_usd"),
        _count("duration_ms"),
        _ts("created_at"),
    )
    op.create_index("ix_llm_calls_run_id", "llm_calls", ["run_id"])
    op.create_index("ix_llm_calls_token_hash", "llm_calls", ["token_hash"])
    op.create_index("llm_calls_created_at", "llm_calls", ["created_at"])


def downgrade() -> None:
    op.drop_table("llm_calls")
    op.drop_table("run_tokens")
