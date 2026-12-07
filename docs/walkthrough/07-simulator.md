# Walkthrough 07: The simulator

## Run it
```powershell
uv run rf-simulator --url http://localhost:8080 --duration 80          # local compose stack
uv run rf-simulator --url http://52.29.21.5 --duration 80 --seed 1     # the deployed VM
uv run rf-simulator --url http://localhost:8080 --scenario burst --scenario background
```
Options: `--duration` (s), `--noise-rate` (background observations/s), `--scenario` (repeatable), `--seed`.

## Timeline (seconds after start)
| Scenario | Sensor | Signal | When | Expected result |
|---|---|---|---|---|
| background | all 3 | weak in-band (below threshold) or strong out-of-band | always | no alert |
| persistent | sensor-tlv-01 | 2437 MHz, ~-35 dBm | 5-50 | HIGH alert opens after 10 s, stays OPEN, auto-resolves ~60 s + grace after it stops |
| burst | sensor-jer-02 | 2450 MHz, ~-30 dBm | 12-16 | no alert (4 s < 10 s min_duration) |
| disappearing | sensor-hfa-03 | 1575.42 MHz, ~-80 dBm | 20-40 | CRITICAL alert opens after 5 s, auto-resolves 30 s + 30 s lateness grace after it stops |

Frequency jitter (+/-0.02 MHz) stays inside the 0.1 MHz dedup tolerance, so each emitter produces one deduplicated alert with a growing occurrence count.

## Verified against the local stack (80 s run)
469 observations, 0 failures. Result: one OPEN ISM alert (45 occurrences), one GNSS alert that auto-resolved 61 s after its last reading, no alert for the burst or the noise.

## Interview Q&A
- **Why real-time instead of replaying fast?** The services use event time plus a wall-clock sweeper; real timestamps exercise both honestly, and ingest rejects timestamps in the future.
- **Why did the GNSS alert resolve after 60 s, not 30 s?** `resolve_after_s` (30) plus `allowed_lateness_s` (30): we wait for late, out-of-order readings before declaring silence (D12).
- **How is it tested?** Generation is pure; tests validate every generated observation against the real `ObservationIn` schema and assert that noise never crosses a threshold.
