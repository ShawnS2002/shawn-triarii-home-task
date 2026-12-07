"""Domain metrics (D18). HTTP request metrics come from the instrumentator."""

from prometheus_client import Counter, Gauge

EVENTS_CONSUMED = Counter(
    "alerts_events_consumed_total",
    "Broker events processed, by outcome",
    ["event_type", "outcome"],  # outcome: applied | duplicate | stale | invalid | failed
)
ALERTS_OPENED = Counter("alerts_opened_total", "Alerts opened", ["rule_id", "severity"])
ALERTS_RESOLVED = Counter("alerts_resolved_total", "Alerts resolved", ["reason"])  # auto|manual
ALERTS_ACTIVE = Gauge("alerts_active", "Alerts currently OPEN or ACKNOWLEDGED", ["state"])
