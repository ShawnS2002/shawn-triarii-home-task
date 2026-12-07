#!/usr/bin/env bash
# Smoke test: usage smoke-test.sh <base-url>. Retries while the stack settles after a deploy.
set -euo pipefail
BASE="${1:?base url required}"

check() {  # check <path> <expected substring>
  for _ in $(seq 1 30); do
    body=$(curl -fsS --max-time 5 "$BASE$1" 2>/dev/null || true)
    if [[ "$body" == *"$2"* ]]; then echo "OK   $1"; return 0; fi
    sleep 5
  done
  echo "FAIL $1 (last response: ${body:-none})"; exit 1
}

check /ingest/health '"status":"ok"'
check /alerts/health '"status":"ok"'
check /api/v1/rules 'rule-ism-high-power'      # ingest API through the proxy, seeded rules present
check /api/v1/alerts '['                        # alerts API routed to the alerts service
check /ingest/metrics 'ingest_'
check /alerts/metrics 'alerts_'
echo "smoke test passed"
