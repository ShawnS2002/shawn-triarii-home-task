"""Pure scenario logic: given the elapsed time, which observations does each sensor report?

Kept free of HTTP and clocks so it is trivially unit-testable. Scenarios mirror the brief:
  background    weak noise in/out of band: must NOT alert
  persistent    strong emitter in the ISM band, long enough to open an alert (rule: 10 s)
  burst         strong but shorter than min_duration: must NOT alert
  disappearing  GNSS-band interference that stops: opens, then auto-resolves (rule: 30 s)
"""

import random
from dataclasses import dataclass
from datetime import datetime

SENSORS = {
    "sensor-tlv-01": (32.0853, 34.7818),
    "sensor-jer-02": (31.7683, 35.2137),
    "sensor-hfa-03": (32.7940, 34.9896),
}
SENSOR_IDS = list(SENSORS)


@dataclass(frozen=True)
class Emitter:
    name: str
    sensor_id: str
    frequency_mhz: float
    power_dbm: float
    start_s: float  # seconds after simulator start
    duration_s: float

    def active(self, t: float) -> bool:
        return self.start_s <= t < self.start_s + self.duration_s


EMITTERS = {
    # >= 10 s above -50 dBm in 2400-2483.5 MHz -> opens a HIGH alert, stays open while it transmits.
    "persistent": Emitter("persistent", "sensor-tlv-01", 2437.0, -35.0, 5, 45),
    # 4 s strong signal in the same band -> shorter than min_duration_s, so no alert.
    "burst": Emitter("burst", "sensor-jer-02", 2450.0, -30.0, 12, 4),
    # GNSS L1 interference above -100 dBm for 20 s, then gone -> alert, then auto-resolve.
    "disappearing": Emitter("disappearing", "sensor-hfa-03", 1575.42, -80.0, 20, 20),
}
SCENARIOS = ("background", *EMITTERS)


def observation(sensor_id: str, ts: datetime, freq: float, power: float, rng: random.Random):
    lat, lon = SENSORS[sensor_id]
    return {
        "sensor_id": sensor_id,
        "timestamp": ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z",
        "frequency_mhz": round(freq, 3),
        "bandwidth_khz": rng.choice([200.0, 1000.0, 20000.0]),
        "power_dbm": round(power, 1),
        "location": {"lat": lat, "lon": lon},
    }


def tick(t: float, ts: datetime, scenarios: set[str], rng: random.Random, noise: int) -> list[dict]:
    """Observations for one second of simulated time (t = seconds since start, ts = UTC now)."""
    out: list[dict] = []
    if "background" in scenarios:
        for _ in range(noise):
            sensor = rng.choice(SENSOR_IDS)
            if rng.random() < 0.5:  # in a watched band but weak: below every threshold
                freq, power = rng.choice([2437.0, 2460.0, 1575.4]), rng.uniform(-115, -101)
            else:  # strong-ish but far from any watched band
                freq, power = rng.uniform(88, 900), rng.uniform(-80, -40)
            out.append(observation(sensor, ts, freq, power, rng))
    for name, e in EMITTERS.items():
        if name in scenarios and e.active(t):
            jitter_f = rng.uniform(-0.02, 0.02)  # stays within the 0.1 MHz dedup tolerance
            out.append(
                observation(
                    e.sensor_id,
                    ts,
                    e.frequency_mhz + jitter_f,
                    e.power_dbm + rng.uniform(-3, 3),
                    rng,
                )
            )
    return out
