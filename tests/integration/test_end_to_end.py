"""End-to-end: HTTP -> ingest -> Postgres -> outbox -> RabbitMQ -> alert service -> Postgres.

These tests exercise the brief's alert lifecycle through the real infrastructure.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.integration

RULE = {
    "rule_id": "rule-test-ism",
    "name": "Test ISM",
    "type": "power_threshold",
    "band": {"min_mhz": 2400.0, "max_mhz": 2483.5},
    "threshold_dbm": -50.0,
    "min_duration_s": 3,
    "resolve_after_s": 2,
    "severity": "HIGH",
}


def obs(sensor: str, seconds_ago: float, power: float = -40.0, freq: float = 2437.0) -> dict:
    ts = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    return {
        "sensor_id": sensor,
        "timestamp": ts.isoformat().replace("+00:00", "Z"),
        "frequency_mhz": freq,
        "bandwidth_khz": 20000,
        "power_dbm": power,
        "location": {"lat": 32.08, "lon": 34.78},
    }


async def wait_for(fn, within_s: float = 10.0, interval: float = 0.2):
    """Poll an async predicate until it returns a truthy value (async flow, no fixed sleeps)."""
    deadline = asyncio.get_running_loop().time() + within_s
    while True:
        result = await fn()
        if result:
            return result
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(interval)


async def test_persistent_emitter_opens_acks_and_auto_resolves(clients):
    ingest, alerts = clients
    assert (await ingest.post("/api/v1/rules", json=RULE)).status_code == 201

    # 6 s of a strong signal (one reading per second) -> persists >= min_duration_s (3 s).
    r = await ingest.post("/api/v1/observations", json=[obs("s1", t) for t in range(6, 0, -1)])
    assert r.status_code == 201, r.text

    async def open_alert():
        items = (await alerts.get("/api/v1/alerts", params={"state": "OPEN"})).json()
        return items[0] if items else None

    alert = await wait_for(open_alert)
    assert alert["rule_id"] == "rule-test-ism"
    assert alert["sensor_ids"] == ["s1"]
    assert alert["occurrences"] == 6
    assert alert["peak_power_dbm"] == -40.0

    # Details include the contributing observations.
    detail = (await alerts.get(f"/api/v1/alerts/{alert['alert_id']}")).json()
    assert detail["observations_total"] == 6

    # Ack: state changes, but updates continue (dedup into the same alert).
    acked = await alerts.post(f"/api/v1/alerts/{alert['alert_id']}/ack")
    assert acked.json()["state"] == "ACKNOWLEDGED"
    await ingest.post("/api/v1/observations", json=obs("s1", 0, power=-30.0))

    async def updated():
        a = (await alerts.get(f"/api/v1/alerts/{alert['alert_id']}")).json()
        return a if a["occurrences"] == 7 else None

    a = await wait_for(updated)
    assert a["state"] == "ACKNOWLEDGED"
    assert a["peak_power_dbm"] == -30.0
    assert len((await alerts.get("/api/v1/alerts")).json()) == 1  # deduplicated

    # Emitter disappears -> auto-resolves after resolve_after_s (2 s) of silence.
    async def resolved():
        a = (await alerts.get(f"/api/v1/alerts/{alert['alert_id']}")).json()
        return a if a["state"] == "RESOLVED" else None

    a = await wait_for(resolved, within_s=15)
    assert a["resolution"] == "auto"


async def test_short_burst_does_not_open_alert(clients):
    ingest, alerts = clients
    await ingest.post("/api/v1/rules", json=RULE)
    # 2 s burst (< min_duration_s) -> no alert.
    r = await ingest.post("/api/v1/observations", json=[obs("s2", t) for t in (2, 1, 0)])
    assert r.status_code == 201
    await asyncio.sleep(2)
    assert (await alerts.get("/api/v1/alerts")).json() == []


async def test_background_noise_does_not_match(clients):
    ingest, alerts = clients
    await ingest.post("/api/v1/rules", json=RULE)
    weak = [obs("s3", t, power=-90.0) for t in range(8, 0, -1)]  # in band, below threshold
    out_of_band = [obs("s3", t, freq=900.0) for t in range(8, 0, -1)]
    assert (await ingest.post("/api/v1/observations", json=weak + out_of_band)).status_code == 201
    await asyncio.sleep(2)
    assert (await alerts.get("/api/v1/alerts")).json() == []
    sensors = (await ingest.get("/api/v1/sensors")).json()
    assert [s["sensor_id"] for s in sensors] == ["s3"]


async def test_manual_resolve_then_new_match_opens_new_alert(clients):
    ingest, alerts = clients
    await ingest.post("/api/v1/rules", json={**RULE, "resolve_after_s": 60})
    await ingest.post("/api/v1/observations", json=[obs("s4", t) for t in range(6, 2, -1)])

    async def one_open():
        items = (await alerts.get("/api/v1/alerts", params={"state": "OPEN"})).json()
        return items[0] if items else None

    first = await wait_for(one_open)
    r = await alerts.post(f"/api/v1/alerts/{first['alert_id']}/resolve")
    assert r.json()["state"] == "RESOLVED" and r.json()["resolution"] == "manual"
    assert (await alerts.post(f"/api/v1/alerts/{first['alert_id']}/ack")).status_code == 409

    # The emitter is still there: further matches open a NEW alert.
    await ingest.post("/api/v1/observations", json=[obs("s4", t) for t in (2, 1, 0)])
    second = await wait_for(one_open)
    assert second["alert_id"] != first["alert_id"]


async def test_disabled_rule_does_not_alert(clients):
    ingest, alerts = clients
    await ingest.post("/api/v1/rules", json=RULE)
    r = await ingest.put(f"/api/v1/rules/{RULE['rule_id']}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    await ingest.post("/api/v1/observations", json=[obs("s5", t) for t in range(6, 0, -1)])
    await asyncio.sleep(2)
    assert (await alerts.get("/api/v1/alerts")).json() == []


async def test_health_reports_dependencies(clients):
    ingest, alerts = clients
    h = (await ingest.get("/health")).json()
    assert h["checks"]["database"] is True and h["checks"]["outbox_backlog"] == 0
    assert (await alerts.get("/health")).json()["checks"]["database"] is True
    assert (await ingest.get("/metrics")).status_code == 200
