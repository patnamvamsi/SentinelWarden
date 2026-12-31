"""0036_capacity: capacity forecasts (ADR-0038, WP-421, WP-422).

``capacity`` holds each resource with a limit, its last forecast (or why there
is none) and whether a person turned its warning on. ``capacity_days`` holds
the highest share used on each past day, so what is normal outlives
Prometheus's own history.

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "capacity",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        # Empty while only one exporter of its kind reports.
        sa.Column("host", sa.Text, nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        # The share of the limit used when last seen; NULL when it has no limit.
        sa.Column("share", sa.Float(53)),
        sa.Column("seen_ts", sa.BigInteger, nullable=False),
        # The last ended day the forecast was made from, as days since 1970.
        sa.Column("forecast_day", sa.Integer),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("growth", sa.Float(53)),
        sa.Column("early_ts", sa.BigInteger),
        sa.Column("mid_ts", sa.BigInteger),
        sa.Column("late_ts", sa.BigInteger),
        # When each warning fired; NULL while it isn't firing.
        sa.Column("slow_fired_ts", sa.BigInteger),
        sa.Column("fast_fired_ts", sa.BigInteger),
        sa.Column("decided_by", sa.Text),
        sa.Column("decided_ts", sa.BigInteger),
        sa.CheckConstraint("state IN ('proposed', 'on', 'off')", name="ck_capacity_state"),
        sa.CheckConstraint("state <> 'on' OR decided_by IS NOT NULL", name="ck_capacity_on"),
        sa.UniqueConstraint("tenant_id", "kind", "host", "name", name="uq_capacity_resource"),
    )
    op.create_table(
        "capacity_days",
        sa.Column("tenant_id", sa.Text, primary_key=True),
        sa.Column("capacity_id", sa.Text, sa.ForeignKey("capacity.id"), primary_key=True),
        sa.Column("day", sa.Integer, primary_key=True),
        sa.Column("peak", sa.Float(53), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("capacity_days")
    op.drop_table("capacity")
