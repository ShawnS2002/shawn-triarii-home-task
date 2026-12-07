"""API validation tests: invalid input is rejected with a clear 422 before any DB work.

The database and relay are replaced by stubs; validation never reaches them.
"""

import pytest
from fastapi.testclient import TestClient
from rf_ingest.config import Settings
from rf_ingest.main import create_app

VALID = {
    "sensor_id": "sensor-03",
    "timestamp": "2026-10-06T10:15:30Z",
    "frequency_mhz": 2437.0,
    "bandwidth_khz": 20000,
    "power_dbm": -42.5,
    "location": {"lat": 32.08, "lon": 34.78},
}


class _UnusableSession:
    """FastAPI opens dependencies (the session) before validating the body, so a session object
    is handed out, but any *use* of it fails the test: validation must reject first."""

    def __getattr__(self, name):
        raise AssertionError("validation must reject before touching the database")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _NoDb:
    def sessions(self):
        return _UnusableSession()


@pytest.fixture
def client():
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@localhost:1/x",
        rabbitmq_url="amqp://u:p@localhost:1/",
        log_json=False,
    )
    app = create_app(settings)
    app.state.settings = settings
    app.state.db = _NoDb()
    return TestClient(app)  # not used as a context manager -> lifespan (DB, broker) not started


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("frequency_mhz", 0.5),
        ("frequency_mhz", 6000.1),
        ("bandwidth_khz", 0),
        ("power_dbm", -151),
        ("power_dbm", 31),
        ("timestamp", "2026-10-06T10:15:30"),  # no timezone
        ("timestamp", "2026-10-06T12:15:30+02:00"),  # not UTC
        ("timestamp", "not-a-date"),
        ("sensor_id", ""),
    ],
)
def test_invalid_single_observation_rejected(client, field, value):
    r = client.post("/api/v1/observations", json={**VALID, field: value})
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "validation_failed"
    assert body["detail"][0]["loc"] == ["body", field]


@pytest.mark.parametrize("missing", list(VALID))
def test_all_fields_required(client, missing):
    obs = {k: v for k, v in VALID.items() if k != missing}
    assert client.post("/api/v1/observations", json=obs).status_code == 422


def test_batch_is_all_or_nothing_and_points_to_bad_item(client):
    batch = [VALID, VALID, {**VALID, "power_dbm": 99}, VALID]
    r = client.post("/api/v1/observations", json=batch)
    assert r.status_code == 422
    assert r.json()["message"] == "Request rejected; nothing was stored."
    assert r.json()["detail"] == [
        {
            "loc": ["body", 2, "power_dbm"],
            "msg": "Input should be less than or equal to 30",
            "type": "less_than_equal",
        }
    ]


def test_future_timestamp_rejected(client):
    r = client.post("/api/v1/observations", json={**VALID, "timestamp": "2099-01-01T00:00:00Z"})
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "timestamp"]


def test_unknown_field_rejected(client):
    r = client.post("/api/v1/observations", json={**VALID, "power_dB": 1})
    assert r.status_code == 422


def test_empty_batch_rejected(client):
    assert client.post("/api/v1/observations", json=[]).status_code == 422


def test_rule_with_inverted_band_rejected(client):
    rule = {
        "rule_id": "r1",
        "name": "x",
        "type": "power_threshold",
        "band": {"min_mhz": 2500, "max_mhz": 2400},
        "threshold_dbm": -50,
        "min_duration_s": 10,
        "resolve_after_s": 60,
        "severity": "HIGH",
    }
    assert client.post("/api/v1/rules", json=rule).status_code == 422


def test_unimplemented_rule_type_rejected(client):
    rule = {
        "rule_id": "r2",
        "name": "x",
        "type": "multi_sensor",
        "band": {"min_mhz": 2400, "max_mhz": 2500},
        "threshold_dbm": -50,
        "min_duration_s": 10,
        "resolve_after_s": 60,
        "severity": "HIGH",
    }
    assert client.post("/api/v1/rules", json=rule).status_code == 422
