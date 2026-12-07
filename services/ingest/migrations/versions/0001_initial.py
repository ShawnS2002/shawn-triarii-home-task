"""initial ingest schema: observations, sensors, rules, rule_conditions, outbox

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
        "observations",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("sensor_id", sa.String(64), nullable=False),
        sa.Column("ts", TS, nullable=False),
        sa.Column("frequency_mhz", sa.Float, nullable=False),
        sa.Column("bandwidth_khz", sa.Float, nullable=False),
        sa.Column("power_dbm", sa.Float, nullable=False),
        sa.Column("lat", sa.Float, nullable=False),
        sa.Column("lon", sa.Float, nullable=False),
        sa.Column("received_at", TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_observations_sensor_ts", "observations", ["sensor_id", "ts"])
    op.create_index("ix_observations_ts", "observations", ["ts"])
    op.create_index("ix_observations_freq", "observations", ["frequency_mhz"])

    op.create_table(
        "sensors",
        sa.Column("sensor_id", sa.String(64), primary_key=True),
        sa.Column("first_seen", TS, nullable=False),
        sa.Column("last_seen", TS, nullable=False),
        sa.Column("last_lat", sa.Float, nullable=False),
        sa.Column("last_lon", sa.Float, nullable=False),
    )

    op.create_table(
        "rules",
        sa.Column("rule_id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("type", sa.String(32), nullable=False),
        sa.Column("band_min_mhz", sa.Float, nullable=False),
        sa.Column("band_max_mhz", sa.Float, nullable=False),
        sa.Column("threshold_dbm", sa.Float, nullable=False),
        sa.Column("min_duration_s", sa.Integer, nullable=False),
        sa.Column("resolve_after_s", sa.Integer, nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("band_min_mhz < band_max_mhz", name="ck_rules_band"),
    )

    op.create_table(
        "rule_conditions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "rule_id",
            sa.String(64),
            sa.ForeignKey("rules.rule_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sensor_id", sa.String(64), nullable=False),
        sa.Column("frequency_mhz", sa.Float, nullable=False),
        sa.Column("first_ts", TS, nullable=False),
        sa.Column("last_ts", TS, nullable=False),
        sa.Column("confirmed", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column(
            "pending_observation_ids",
            postgresql.ARRAY(sa.BigInteger),
            nullable=False,
            server_default="{}",
        ),
    )
    op.create_index("ix_rule_conditions_rule_sensor", "rule_conditions", ["rule_id", "sensor_id"])

    op.create_table(
        "outbox",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False, unique=True),
        sa.Column("routing_key", sa.String(64), nullable=False),
        sa.Column("payload", postgresql.JSONB, nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.Column("published_at", TS, nullable=True),
    )
    op.create_index(
        "ix_outbox_unpublished",
        "outbox",
        ["id"],
        postgresql_where=sa.text("published_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("outbox")
    op.drop_table("rule_conditions")
    op.drop_table("rules")
    op.drop_table("sensors")
    op.drop_table("observations")
