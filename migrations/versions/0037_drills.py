"""0037_drills: resilience drills a person causes and the product times (ADR-0040, WP-441).

One row per drill: which service, what it should be called, how quickly it
should be noticed, and when a person said it began and ended. The result is
worked out from the case that followed, so it isn't stored.

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "drills",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("service", sa.Text, nullable=False),
        # The taxonomy label triage should give it.
        sa.Column("label", sa.Text, nullable=False),
        # A case should open within this long.
        sa.Column("limit_s", sa.Integer, nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("started_ts", sa.BigInteger, nullable=False),
        sa.Column("started_by", sa.Text, nullable=False),
        sa.Column("ended_ts", sa.BigInteger),
        sa.Column("ended_by", sa.Text),
        sa.CheckConstraint("state IN ('running', 'ended', 'cancelled')", name="ck_drills_state"),
        sa.CheckConstraint("state = 'running' OR ended_ts IS NOT NULL", name="ck_drills_ended"),
    )
    op.create_index("ix_drills_service", "drills", ["tenant_id", "service", "started_ts"])
    # One at a time on a service, or nobody could say which one a case belongs to.
    op.create_index(
        "ux_drills_running",
        "drills",
        ["tenant_id", "service"],
        unique=True,
        postgresql_where=sa.text("state = 'running'"),
        sqlite_where=sa.text("state = 'running'"),
    )


def downgrade() -> None:
    op.drop_index("ux_drills_running", table_name="drills")
    op.drop_index("ix_drills_service", table_name="drills")
    op.drop_table("drills")
