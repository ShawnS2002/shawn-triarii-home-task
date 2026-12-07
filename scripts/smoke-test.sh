#!/usr/bin/env bash
# Smoke test: usage smoke-test.sh <base-url>. Retries while the stack settles after a deploy.
#
# Every check asserts something only the intended service returns. Both services answer /health
# with "status":"ok", so a health check alone can't tell whether Nginx routed to the right one
# (this hid a stale-upstream bug once: /ingest/health was answered by the alerts container).
set -euo pipefail
BASE="${1:?base url required}"

matches() {  # matches <body> <pattern>...   pattern "!x" means "must NOT contain x"
  local body="$1"; shift
  for p in "$@"; do
    if [[ "$p" == '!'* ]]; then
      [[ "$body" != *"${p:1}"* ]] || return 1
    else
      [[ "$body" == *"$p"* ]] || return 1
    fi
  done
}

check() {  # check <path> <pattern>...
  local path="$1"; shift
  for _ in $(seq 1 30); do
    body=$(curl -fsS --max-time 5 "$BASE$path" 2>/dev/null || true)
    if [[ -n "$body" ]] && matches "$body" "$@"; then echo "OK   $path"; return 0; fi
    sleep 5
  done
  echo "FAIL $path (last response: ${body:-none})"; exit 1
}

# Only ingest's health reports the outbox backlog.
check /ingest/health '"status":"ok"' '"outbox_backlog"'
check /alerts/health '"status":"ok"' '!"outbox_backlog"'
check /api/v1/rules 'rule-ism-high-power'      # ingest API through the proxy, seeded rules present
check /api/v1/alerts '['                        # alerts API (ingest would 404 here)
check /ingest/metrics 'ingest_observations_ingested_total' '!alerts_events_consumed_total'
check /alerts/metrics 'alerts_events_consumed_total' '!ingest_observations_ingested_total'
echo "smoke test passed"
