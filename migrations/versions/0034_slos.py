"""0034_slos: reliability targets and their stored hours (ADR-0037, WP-411).

``slo_hours`` holds one row per SLO and past hour, written once. The budget
is worked out from it, because Prometheus keeps less history than the 28-day
window needs.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "slos",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("tenant_id", sa.Text, nullable=False),
        sa.Column("service", sa.Text, nullable=False),
        sa.Column("measure", sa.Text, nullable=False),
        sa.Column("state", sa.Text, nullable=False),
        # Basis points: 9950 is 99.5%.
        sa.Column("target_bp", sa.Integer),
        sa.Column("proposed_bp", sa.Integer),
        sa.Column("reason", sa.Text, nullable=False),
        # What the last daily measurement found, in minutes.
        sa.Column("good", sa.Integer, nullable=False),
        sa.Column("bad", sa.Integer, nullable=False),
        sa.Column("unknown", sa.Integer, nullable=False),
        # The first minute the signal was seen: nothing before it counts.
        sa.Column("since_ts", sa.BigInteger, nullable=False),
        sa.Column("measured_ts", sa.BigInteger, nullable=False),
        sa.Column("decided_by", sa.Text),
        sa.Column("decided_ts", sa.BigInteger),
        sa.CheckConstraint("state IN ('proposed', 'enabled', 'off')", name="ck_slos_state"),
        sa.CheckConstraint(
            "state <> 'enabled' OR (target_bp IS NOT NULL AND decided_by IS NOT NULL)",
            name="ck_slos_enabled",
        ),
        sa.UniqueConstraint("tenant_id", "service", "measure", name="uq_slos_measure"),
    )
    op.create_table(
        "slo_hours",
        sa.Column("tenant_id", sa.Text, primary_key=True),
        sa.Column("slo_id", sa.Text, sa.ForeignKey("slos.id"), primary_key=True),
        sa.Column("hour_ts", sa.BigInteger, primary_key=True),
        sa.Column("good", sa.Integer, nullable=False),
        sa.Column("unknown", sa.Integer, nullable=False),
        # Which minutes were bad, as a JSON list of 0 to 59.
        sa.Column("bad_minutes", sa.Text, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("slo_hours")
    op.drop_table("slos")
