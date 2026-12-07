"""RF traffic simulator: posts realistic observations to the ingest API in real time.

rf-simulator --url http://localhost --duration 90
rf-simulator --url http://<vm-ip> --scenario persistent --scenario burst
"""

import argparse
import random
import sys
import time
from datetime import UTC, datetime

import httpx

from rf_simulator.scenarios import SCENARIOS, tick


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rf-simulator", description=__doc__.split("\n")[0])
    p.add_argument("--url", default="http://localhost", help="base URL of the API (via Nginx)")
    p.add_argument("--duration", type=int, default=90, help="seconds to run (default 90)")
    p.add_argument("--noise-rate", type=int, default=5, help="background observations/second")
    p.add_argument(
        "--scenario",
        action="append",
        choices=SCENARIOS,
        help="repeatable; default: all scenarios",
    )
    p.add_argument("--seed", type=int, default=None, help="random seed (reproducible runs)")
    return p


def run(
    client: httpx.Client, scenarios: set[str], duration: int, noise: int, seed: int | None
) -> tuple[int, int]:
    """Send one batch per second for `duration` seconds. Returns (observations sent, failures)."""
    rng = random.Random(seed)
    start = time.monotonic()
    sent = failures = 0
    for second in range(duration):
        batch = tick(float(second), datetime.now(UTC), scenarios, rng, noise)
        if batch:
            try:
                r = client.post("/api/v1/observations", json=batch)
                if r.status_code == 201:
                    sent += len(batch)
                else:
                    failures += 1
                    print(f"t={second:>3}s  rejected: HTTP {r.status_code} {r.text[:200]}")
            except httpx.HTTPError as exc:
                failures += 1
                print(f"t={second:>3}s  request failed: {exc}")
        if second % 10 == 0:
            print(f"t={second:>3}s  sent so far: {sent}")
        time.sleep(max(0.0, start + second + 1 - time.monotonic()))  # keep a steady 1 s cadence
    return sent, failures


def main() -> None:
    args = build_parser().parse_args()
    scenarios = set(args.scenario or SCENARIOS)
    print(f"target={args.url} scenarios={sorted(scenarios)} duration={args.duration}s")
    with httpx.Client(base_url=args.url.rstrip("/"), timeout=10) as client:
        sent, failures = run(client, scenarios, args.duration, args.noise_rate, args.seed)
    print(f"done: {sent} observations sent, {failures} failed requests")
    sys.exit(1 if failures else 0)
