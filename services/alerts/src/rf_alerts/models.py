"""Alert service tables (live in alerts_db only, D10). Created by Alembic migrations."""

from datetime import datetime

from sqlalchemy import (
    ARRAY,
    BigInteger,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class AlertState:
    OPEN = "OPEN"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    RESOLVED = "RESOLVED"
    ACTIVE = (OPEN, ACKNOWLEDGED)  # states that still receive updates (dedup target)


class Alert(Base):
    __tablename__ = "alerts"

    alert_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    rule_id: Mapped[str] = mapped_column(String(64), nullable=False)
    rule_name: Mapped[str] = mapped_column(String(200), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    # Signal identity (D14): rule + sensor + frequency (within tolerance).
    sensor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    frequency_mhz: Mapped[float] = mapped_column(Float, nullable=False)
    sensor_ids: Mapped[list[str]] = mapped_column(ARRAY(String(64)), nullable=False)
    # Aggregates over contributing observations, all in EVENT time (D12).
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, nullable=False)
    peak_power_dbm: Mapped[float] = mapped_column(Float, nullable=False)
    # Rule snapshot taken when the alert opened (D10): later rule edits don't change it.
    resolve_after_s: Mapped[int] = mapped_column(Integer, nullable=False)
    # Lifecycle bookkeeping (processing time).
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution: Mapped[str | None] = mapped_column(String(16))  # "auto" | "manual"

    __table_args__ = (
        Index("ix_alerts_signal", "rule_id", "sensor_id", "state"),
        Index("ix_alerts_state_last_seen", "state", "last_seen"),
    )


class AlertObservation(Base):
    """Copies of contributing observations (denormalized from events, D10).

    Primary key (alert_id, observation_id) is what makes event processing idempotent: a
    redelivered event re-inserts nothing, so aggregates can't be double-counted (D3).
    """

    __tablename__ = "alert_observations"

    alert_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("alerts.alert_id", ondelete="CASCADE"), primary_key=True
    )
    observation_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    sensor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    frequency_mhz: Mapped[float] = mapped_column(Float, nullable=False)
    bandwidth_khz: Mapped[float] = mapped_column(Float, nullable=False)
    power_dbm: Mapped[float] = mapped_column(Float, nullable=False)
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lon: Mapped[float] = mapped_column(Float, nullable=False)
