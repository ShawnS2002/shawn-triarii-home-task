"""API models (the HTTP contract). Separate from the table models (D11).

Validation lives here, declaratively: FastAPI rejects an invalid body with 422 before any handler
code runs. With all-or-nothing batches (D8), one invalid item rejects the whole request.
"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from rf_common.events import Severity

ID_PATTERN = r"^[A-Za-z0-9._-]+$"
MAX_BATCH = 1000  # bounds request size/transaction length; documented in the README


class _Strict(BaseModel):
    # extra="forbid": unknown fields are an error (catches typos like "power_dB").
    # allow_inf_nan=False: NaN/Infinity are not valid measurements.
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


# --- Observations -------------------------------------------------------------------------


class Location(_Strict):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class ObservationIn(_Strict):
    sensor_id: str = Field(min_length=1, max_length=64, pattern=ID_PATTERN)
    # AwareDatetime: a timestamp without a timezone ("2026-10-06T10:15:30") is rejected.
    timestamp: AwareDatetime
    frequency_mhz: float = Field(ge=1, le=6000)
    bandwidth_khz: float = Field(gt=0)
    power_dbm: float = Field(ge=-150, le=30)
    location: Location

    @field_validator("timestamp")
    @classmethod
    def must_be_utc(cls, v: datetime) -> datetime:
        # The brief requires ISO-8601 *UTC*: accept "Z" or "+00:00", reject other offsets.
        if v.utcoffset() is None or v.utcoffset().total_seconds() != 0:
            raise ValueError("timestamp must be UTC (suffix 'Z' or '+00:00')")
        return v


# One observation or a non-empty array of them (bounded).
ObservationBatch = Annotated[list[ObservationIn], Field(min_length=1, max_length=MAX_BATCH)]


class IngestResult(BaseModel):
    accepted: int
    observation_ids: list[int]


class ObservationOut(BaseModel):
    id: int
    sensor_id: str
    timestamp: datetime
    frequency_mhz: float
    bandwidth_khz: float
    power_dbm: float
    location: Location
    received_at: datetime


class SensorOut(BaseModel):
    sensor_id: str
    first_seen: datetime
    last_seen: datetime
    last_location: Location


# --- Rules --------------------------------------------------------------------------------


class Band(_Strict):
    min_mhz: float = Field(ge=1, le=6000)
    max_mhz: float = Field(ge=1, le=6000)

    @model_validator(mode="after")
    def ordered(self) -> "Band":
        if self.min_mhz >= self.max_mhz:
            raise ValueError("band.min_mhz must be lower than band.max_mhz")
        return self


class RuleFields(_Strict):
    name: str = Field(min_length=1, max_length=200)
    # Only power_threshold is implemented (D15); other types are rejected with a clear message.
    type: Literal["power_threshold"]
    band: Band
    threshold_dbm: float = Field(ge=-150, le=30)
    min_duration_s: int = Field(ge=0, le=86_400)
    resolve_after_s: int = Field(gt=0, le=86_400)
    severity: Severity
    enabled: bool = True


class RuleCreate(RuleFields):
    rule_id: str = Field(min_length=1, max_length=64, pattern=ID_PATTERN)


class RuleUpdate(_Strict):
    """Partial update: send only the fields to change, e.g. {"enabled": false}.

    The merged result is re-validated as a full rule, so cross-field rules still hold.
    """

    name: str | None = None
    type: Literal["power_threshold"] | None = None
    band: Band | None = None
    threshold_dbm: float | None = None
    min_duration_s: int | None = None
    resolve_after_s: int | None = None
    severity: Severity | None = None
    enabled: bool | None = None


class RuleOut(RuleCreate):
    model_config = ConfigDict(extra="ignore")
    created_at: datetime
    updated_at: datetime
