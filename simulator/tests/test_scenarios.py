import random
from datetime import UTC, datetime

from rf_ingest.schemas import ObservationIn
from rf_simulator.scenarios import EMITTERS, SCENARIOS, tick

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_all_generated_observations_pass_ingest_validation():
    rng = random.Random(1)
    for t in range(0, 60):
        for o in tick(float(t), NOW, set(SCENARIOS), rng, noise=20):
            ObservationIn.model_validate(o)  # raises if the simulator sends something invalid


def test_emitters_follow_their_time_windows():
    rng = random.Random(1)
    e = EMITTERS["burst"]
    before = tick(e.start_s - 1, NOW, {"burst"}, rng, 0)
    during = tick(e.start_s, NOW, {"burst"}, rng, 0)
    after = tick(e.start_s + e.duration_s, NOW, {"burst"}, rng, 0)
    assert (len(before), len(during), len(after)) == (0, 1, 0)


def test_background_never_exceeds_alert_thresholds():
    rng = random.Random(7)
    ism = (2400.0, 2483.5, -50.0)
    gnss = (1574.42, 1576.42, -100.0)
    for _ in range(200):
        for o in tick(0.0, NOW, {"background"}, rng, noise=10):
            f, p = o["frequency_mhz"], o["power_dbm"]
            for lo, hi, thr in (ism, gnss):
                assert not (lo <= f <= hi and p > thr), o
