"""initial alerts schema: alerts, alert_observations

Revision ID: 0001
Revises:
Create Date: 2026-12-07
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "alerts",
        sa.Column("alert_id", sa.String(32), primary_key=True),
        sa.Column("rule_id", sa.String(64), nullable=False),
        sa.Column("rule_name", sa.String(200), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("sensor_id", sa.String(64), nullable=False),
        sa.Column("frequency_mhz", sa.Float, nullable=False),
        sa.Column("sensor_ids", postgresql.ARRAY(sa.String(64)), nullable=False),
        sa.Column("first_seen", TS, nullable=False),
        sa.Column("last_seen", TS, nullable=False),
        sa.Column("occurrences", sa.Integer, nullable=False),
        sa.Column("peak_power_dbm", sa.Float, nullable=False),
        sa.Column("resolve_after_s", sa.Integer, nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("acknowledged_at", TS, nullable=True),
        sa.Column("resolved_at", TS, nullable=True),
        sa.Column("resolution", sa.String(16), nullable=True),
        sa.CheckConstraint("state IN ('OPEN', 'ACKNOWLEDGED', 'RESOLVED')", name="ck_alerts_state"),
    )
    op.create_index("ix_alerts_signal", "alerts", ["rule_id", "sensor_id", "state"])
    op.create_index("ix_alerts_state_last_seen", "alerts", ["state", "last_seen"])

    op.create_table(
        "alert_observations",
        sa.Column(
            "alert_id",
            sa.String(32),
            sa.ForeignKey("alerts.alert_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("observation_id", sa.BigInteger, primary_key=True),
        sa.Column("sensor_id", sa.String(64), nullable=False),
        sa.Column("ts", TS, nullable=False),
        sa.Column("frequency_mhz", sa.Float, nullable=False),
        sa.Column("bandwidth_khz", sa.Float, nullable=False),
        sa.Column("power_dbm", sa.Float, nullable=False),
        sa.Column("lat", sa.Float, nullable=False),
        sa.Column("lon", sa.Float, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("alert_observations")
    op.drop_table("alerts")
