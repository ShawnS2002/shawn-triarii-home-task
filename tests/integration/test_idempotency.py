"""The alert service must tolerate at-least-once delivery: the same event twice changes nothing."""

from datetime import UTC, datetime, timedelta

import pytest
from rf_alerts.lifecycle import apply_event
from rf_alerts.models import Alert
from rf_common.db import Database
from rf_common.events import ConditionEvent

pytestmark = pytest.mark.integration


def _event(obs_ids: list[int], start: datetime) -> ConditionEvent:
    return ConditionEvent.model_validate(
        {
            "event_type": "condition.confirmed",
            "produced_at": datetime.now(UTC),
            "rule": {
                "rule_id": "r1",
                "name": "r1",
                "type": "power_threshold",
                "severity": "HIGH",
                "resolve_after_s": 60,
            },
            "sensor_id": "s1",
            "frequency_mhz": 2437.0,
            "observations": [
                {
                    "observation_id": i,
                    "sensor_id": "s1",
                    "timestamp": start + timedelta(seconds=i),
                    "frequency_mhz": 2437.0,
                    "bandwidth_khz": 20000,
                    "power_dbm": -40.0 + i,
                    "lat": 32.0,
                    "lon": 34.0,
                }
                for i in obs_ids
            ],
        }
    )


async def test_redelivered_event_is_not_double_counted(clean_db):
    db = Database(clean_db["alerts"])
    start = datetime.now(UTC) - timedelta(seconds=30)
    try:
        event = _event([1, 2, 3], start)
        async with db.sessions() as s:
            first = await apply_event(s, event, tolerance=0.1)
            await s.commit()
        async with db.sessions() as s:
            again = await apply_event(s, event, tolerance=0.1)  # same event: a redelivery
            await s.commit()
        # Overlapping event (obs 3 already counted, obs 4 new), delivered out of order-ish.
        async with db.sessions() as s:
            overlap = await apply_event(s, _event([3, 4], start), tolerance=0.1)
            await s.commit()

        assert first.opened and first.new_observations == 3
        assert again.outcome == "duplicate" and again.alert_id == first.alert_id
        assert overlap.new_observations == 1

        async with db.sessions() as s:
            alert = await s.get(Alert, first.alert_id)
            assert alert.occurrences == 4
            assert alert.peak_power_dbm == -36.0
            assert alert.first_seen == start + timedelta(seconds=1)
            assert alert.last_seen == start + timedelta(seconds=4)
    finally:
        await db.dispose()
