"""Domain metrics (D18). HTTP request metrics come from the instrumentator."""

from prometheus_client import Counter, Gauge

OBSERVATIONS_INGESTED = Counter(
    "ingest_observations_ingested_total", "Observations stored", ["sensor_id"]
)
REQUESTS_REJECTED = Counter(
    "ingest_requests_rejected_total", "Observation requests rejected by validation"
)
LATE_OBSERVATIONS = Counter(
    "ingest_late_observations_total",
    "Matching observations too late to affect condition state (stored, not evaluated)",
    ["rule_id"],
)
CONDITIONS_CONFIRMED = Counter(
    "ingest_conditions_confirmed_total", "Conditions that persisted >= min_duration_s", ["rule_id"]
)
EVENTS_PUBLISHED = Counter(
    "ingest_events_published_total", "Outbox events published to RabbitMQ", ["routing_key"]
)
PUBLISH_FAILURES = Counter("ingest_publish_failures_total", "Failed outbox publish attempts")
OUTBOX_BACKLOG = Gauge("ingest_outbox_backlog", "Unpublished outbox events")
