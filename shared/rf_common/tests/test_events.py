from datetime import UTC, datetime

import pytest
from pydantic import ValidationError
from rf_common.events import ConditionEvent, EventType


def _event(**overrides):
    base = {
        "event_type": "condition.confirmed",
        "produced_at": datetime(2026, 10, 6, 10, 15, 40, tzinfo=UTC),
        "rule": {
            "rule_id": "rule-ism-high-power",
            "name": "High power in protected ISM band",
            "type": "power_threshold",
            "severity": "HIGH",
            "resolve_after_s": 60,
        },
        "sensor_id": "sensor-03",
        "frequency_mhz": 2437.0,
        "observations": [
            {
                "observation_id": 1,
                "sensor_id": "sensor-03",
                "timestamp": "2026-10-06T10:15:30Z",
                "frequency_mhz": 2437.0,
                "bandwidth_khz": 20000,
                "power_dbm": -42.5,
                "lat": 32.08,
                "lon": 34.78,
            }
        ],
    }
    base.update(overrides)
    return base


def test_round_trip_json():
    """The producer's JSON must be accepted unchanged by the consumer."""
    event = ConditionEvent.model_validate(_event())
    again = ConditionEvent.model_validate_json(event.model_dump_json())
    assert again == event
    assert again.event_type is EventType.CONDITION_CONFIRMED


def test_event_requires_observations():
    with pytest.raises(ValidationError):
        ConditionEvent.model_validate(_event(observations=[]))


def test_unknown_event_type_rejected():
    with pytest.raises(ValidationError):
        ConditionEvent.model_validate(_event(event_type="condition.bogus"))
