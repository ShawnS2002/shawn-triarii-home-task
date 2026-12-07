"""Broker message contract between the ingest service (producer) and alert service (consumer).

Both services import these classes, so the producer serializes and the consumer validates with
the same schema and the two can't drift apart (D24).

Topology (D17):
    exchange  rf.events   (topic, durable)
    routing   condition.confirmed | condition.match
    queue     alerts.conditions (durable) bound with "condition.*"
"""

from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

EXCHANGE_NAME = "rf.events"
ALERTS_QUEUE = "alerts.conditions"
ALERTS_DLX = "rf.events.dlx"  # dead-letter exchange for messages that keep failing
ALERTS_DLQ = "alerts.conditions.dlq"

# Default tolerance for "same signal" (D14). Both services read it from config; this is
# only the shared default so the two services agree out of the box.
DEFAULT_FREQ_TOLERANCE_MHZ = 0.1

SCHEMA_VERSION = 1


class EventType(StrEnum):
    # Ingest confirmed that a condition persisted >= min_duration_s (opens or updates an alert).
    CONDITION_CONFIRMED = "condition.confirmed"
    # A further match for an already-confirmed condition (updates the alert).
    CONDITION_MATCH = "condition.match"


class Severity(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class ObservationRef(BaseModel):
    """A copy of a contributing observation (denormalized into the alert service, D10)."""

    observation_id: int  # primary key in ingest_db; used for idempotent inserts downstream
    sensor_id: str
    timestamp: datetime
    frequency_mhz: float
    bandwidth_khz: float
    power_dbm: float
    lat: float
    lon: float


class RuleSnapshot(BaseModel):
    """The rule as it was when the event was produced.

    The alert service never reads the ingest service's rules table (D10), so everything it needs
    to manage the lifecycle travels with the event.
    """

    rule_id: str
    name: str
    type: str
    severity: Severity
    resolve_after_s: int


class ConditionEvent(BaseModel):
    """One message on the broker."""

    schema_version: Literal[1] = SCHEMA_VERSION
    event_id: UUID = Field(default_factory=uuid4)
    event_type: EventType
    produced_at: datetime  # processing time at the producer (for debugging/latency only)
    rule: RuleSnapshot
    sensor_id: str
    frequency_mhz: float  # representative frequency of the signal
    observations: list[ObservationRef] = Field(min_length=1)
