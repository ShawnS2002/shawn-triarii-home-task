"""API models of the alert service (the HTTP contract)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel
from rf_common.events import Severity

State = Literal["OPEN", "ACKNOWLEDGED", "RESOLVED"]


class AlertOut(BaseModel):
    """Matches the alert model in the brief, plus lifecycle bookkeeping fields."""

    alert_id: str
    rule_id: str
    rule_name: str
    state: State
    severity: Severity
    frequency_mhz: float
    sensor_ids: list[str]
    first_seen: datetime
    last_seen: datetime
    occurrences: int
    peak_power_dbm: float
    resolve_after_s: int
    created_at: datetime
    acknowledged_at: datetime | None
    resolved_at: datetime | None
    resolution: Literal["auto", "manual"] | None


class ContributingObservation(BaseModel):
    observation_id: int
    sensor_id: str
    timestamp: datetime
    frequency_mhz: float
    bandwidth_khz: float
    power_dbm: float
    lat: float
    lon: float


class AlertDetail(AlertOut):
    observations: list[ContributingObservation]
    observations_total: int  # may exceed the returned list (capped, newest first)
