"""Ingest service tables (live in ingest_db only, D10).

The schema itself is created by Alembic migrations (migrations/versions); these classes map the
tables for queries. Keep both in sync.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Observation(Base):
    __tablename__ = "observations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    sensor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)  # event time
    frequency_mhz: Mapped[float] = mapped_column(Float, nullable=False)
    bandwidth_khz: Mapped[float] = mapped_column(Float, nullable=False)
    power_dbm: Mapped[float] = mapped_column(Float, nullable=False)
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lon: Mapped[float] = mapped_column(Float, nullable=False)
    received_at: Mapped[datetime] = mapped_column(  # processing time, for debugging/latency
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        # Serves "by sensor + time range" queries (the most common access path).
        Index("ix_observations_sensor_ts", "sensor_id", "ts"),
        # Serves "time range" and "frequency range" queries without a sensor filter.
        Index("ix_observations_ts", "ts"),
        Index("ix_observations_freq", "frequency_mhz"),
    )


class Sensor(Base):
    __tablename__ = "sensors"

    sensor_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_lat: Mapped[float] = mapped_column(Float, nullable=False)
    last_lon: Mapped[float] = mapped_column(Float, nullable=False)


class Rule(Base):
    __tablename__ = "rules"

    rule_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    band_min_mhz: Mapped[float] = mapped_column(Float, nullable=False)
    band_max_mhz: Mapped[float] = mapped_column(Float, nullable=False)
    threshold_dbm: Mapped[float] = mapped_column(Float, nullable=False)
    min_duration_s: Mapped[int] = mapped_column(Integer, nullable=False)
    resolve_after_s: Mapped[int] = mapped_column(Integer, nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class RuleCondition(Base):
    """Per (rule, sensor, frequency) condition state: 'pending -> confirmed' (D9, D13)."""

    __tablename__ = "rule_conditions"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    rule_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("rules.rule_id", ondelete="CASCADE"), nullable=False
    )
    sensor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    frequency_mhz: Mapped[float] = mapped_column(Float, nullable=False)
    first_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Observations collected while pending; sent with condition.confirmed, then cleared.
    pending_observation_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger), nullable=False, default=list
    )

    __table_args__ = (Index("ix_rule_conditions_rule_sensor", "rule_id", "sensor_id"),)


class OutboxEvent(Base):
    """Transactional outbox (D30): events written in the same transaction as the data."""

    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, unique=True)
    routing_key: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # Partial index: only unpublished rows, which is exactly what the relay scans.
        Index(
            "ix_outbox_unpublished",
            "id",
            postgresql_where="published_at IS NULL",
        ),
    )
