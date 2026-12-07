# Walkthrough 03: The Alert Service and the Integration Tests

This document explains how the alert service consumes events and manages the alert lifecycle, and how the end-to-end tests prove the whole system works. Likely interview questions with short answers are at the end.

Decisions referenced: D3 (RabbitMQ, at-least-once), D10 (database per service), D12 (time semantics), D14 (signal identity), D17 (aio-pika, DLQ), D26 (one process), D29 (testcontainers), D31 (no locking in ingest).

---

## 1. Responsibilities

```
 RabbitMQ: alerts.conditions
        │  condition.confirmed / condition.match
        ▼
 ┌───────────────────────┐      ┌────────────────────────────┐
 │ Consumer (sequential) │─────►│ lifecycle.apply_event()    │──► alerts_db
 └───────────────────────┘      │  dedup · idempotent upsert │
                                └────────────────────────────┘
 ┌───────────────────────┐
 │ Sweeper (every 5 s)   │──── auto-resolve silent alerts ───► alerts_db
 └───────────────────────┘
 ┌───────────────────────┐
 │ HTTP API              │──── list / details / ack / resolve ► alerts_db
 └───────────────────────┘
```

All three run in **one process** (D26). The consumer and sweeper are background tasks started in the FastAPI *lifespan* hook and cancelled cleanly on shutdown.

| File | Role |
|---|---|
| [`models.py`](../../services/alerts/src/rf_alerts/models.py) + [`migrations/`](../../services/alerts/migrations) | `alerts`, `alert_observations` |
| [`lifecycle.py`](../../services/alerts/src/rf_alerts/lifecycle.py) | Applying events, ack/resolve transitions, auto-resolve |
| [`worker.py`](../../services/alerts/src/rf_alerts/worker.py) | RabbitMQ consumer and sweeper loops |
| [`api.py`](../../services/alerts/src/rf_alerts/api.py) / [`schemas.py`](../../services/alerts/src/rf_alerts/schemas.py) | HTTP API |
| [`metrics.py`](../../services/alerts/src/rf_alerts/metrics.py) | Domain metrics |

---

## 2. Data model (`alerts_db`)

**`alerts`:** one row per alert. The fields come straight from the brief's model, plus a few extras:

| Column(s) | Why |
|---|---|
| `alert_id` like `alrt-7f3c9a01b2de` | Matches the brief's format. 48 random bits from `secrets.token_hex`, so it's unguessable and collision-safe at this scale. |
| `state` + a check constraint | The database itself refuses any state other than OPEN, ACKNOWLEDGED or RESOLVED |
| `rule_id`, `sensor_id`, `frequency_mhz` | **Signal identity** (D14), used for deduplication |
| `sensor_ids` (array) | The brief's model; with per-sensor identity it holds one sensor |
| `first_seen`, `last_seen`, `occurrences`, `peak_power_dbm` | Aggregates, all computed from **event time** |
| `rule_name`, `severity`, `resolve_after_s` | **Rule snapshot** from the event (D10): later rule edits don't change open alerts |
| `created_at`, `acknowledged_at`, `resolved_at`, `resolution` (`auto`/`manual`) | Audit trail of the lifecycle (processing time) |

**`alert_observations`:** copies of the contributing observations. **Primary key `(alert_id, observation_id)`**, which is the foundation of idempotency (§4).

Neither table references `ingest_db`. Everything arrives in the event (database-per-service, D10).

---

## 3. The state machine

```
   OPEN ──── ack ────► ACKNOWLEDGED
     │                     │
     └── resolve / auto ───┴──► RESOLVED   (terminal: new matches open a NEW alert)
```

| Request | From OPEN | From ACKNOWLEDGED | From RESOLVED |
|---|---|---|---|
| `POST /ack` | → ACKNOWLEDGED | no-op (idempotent), 200 | **409 Conflict** |
| `POST /resolve` | → RESOLVED (manual) | → RESOLVED (manual) | no-op (idempotent), 200 |
| New matching event | update | **update** (ack doesn't stop updates) | stays resolved; a **new** alert opens |

**Why idempotent no-ops?** Clients retry on network errors. Repeating "acknowledge" or "resolve" should succeed, not fail. Only *contradictory* requests (acknowledging something already resolved) are a conflict.

**Locking.** `ack` and `resolve` read the alert with `SELECT … FOR UPDATE`, so a manual transition can't interleave with the consumer or sweeper changing the same row.

---

## 4. Applying an event: `lifecycle.apply_event()`

Runs inside one transaction. The consumer commits, then acks.

```
1. Find the ACTIVE alert for this signal:
     same rule_id, same sensor_id, state ∈ {OPEN, ACKNOWLEDGED},
     |frequency − event.frequency| ≤ tolerance  → nearest one, locked FOR UPDATE
2. None found?
     a. stale guard: if the last RESOLVED alert for this signal already covers
        this evidence (event's newest ts ≤ its last_seen) → ignore ("stale")
     b. otherwise create a new OPEN alert
3. INSERT the observation copies … ON CONFLICT DO NOTHING RETURNING observation_id
     → returns ONLY the observations not seen before
4. Nothing new? → "duplicate" (a redelivery), change nothing
5. Update aggregates from the NEW observations only:
     occurrences += n, first_seen = min, last_seen = max, peak = max, sensor_ids ∪
```

### Deduplication (the brief's requirement)

> *"While an alert for the same rule and the same signal is OPEN or ACKNOWLEDGED, new matching observations update it instead of creating a new alert."*

Step 1 implements this. It also explains a subtle design choice: the alert service deduplicates by **signal identity**, not by ingest's internal condition ID. Suppose an emitter pauses for 6 seconds, longer than ingest's `max_gap_s`. Ingest resets its condition and later sends a fresh `condition.confirmed`. The alert, however, is still OPEN because `resolve_after_s` is 60 s, so that event correctly **updates the same alert** rather than opening a duplicate.

### Idempotency (why at-least-once delivery is safe)

RabbitMQ can deliver a message more than once: after a consumer crash, a lost ack, or a relay re-publish (D30). Step 3 makes this harmless:
- **Each observation is inserted at most once per alert,** enforced by the primary key.
- **`RETURNING` reports which rows were actually inserted,** and aggregates are updated **only for those**.
- **Result:** the same event processed twice gives the same result as processing it once. `test_redelivered_event_is_not_double_counted` checks this, including a *partially* overlapping event where one observation is new and one isn't.

### Event time and order-independence

`first_seen` / `last_seen` / `peak` use `min` / `max` over observation timestamps, not "latest message wins". Events can arrive in any order, and the alert converges to the same values.

### The stale-event guard

Without it, an old event redelivered *after* the alert auto-resolved would reopen a phantom alert. Rule: an event can open a new alert only if it contains evidence **newer** than the last resolved alert for that signal. Genuine new activity after a resolve (the brief's *"a new match after resolution opens a new alert"*) always has newer timestamps, so it passes.

---

## 5. The consumer: `worker.py`

```python
async with queue.iterator() as messages:
    async for message in messages:      # ONE message at a time
        await self._handle(message)
```

| Behavior | Why |
|---|---|
| **Sequential processing** | Two events for the same signal can never be applied concurrently. This keeps dedup race-free in this service, and it's the downstream safety net for ingest's no-locking decision (D31). |
| **`prefetch_count = 20`** | RabbitMQ sends at most 20 unacknowledged messages ahead: a small buffer for throughput, bounded for memory and fairness (*backpressure*). |
| **Ack after commit** | If the process dies between commit and ack, the message is redelivered and idempotency absorbs it. Acking *before* the commit could lose the event. |
| **Reconnect loop with backoff** (1 → 30 s) | Survives broker restarts (e.g. during a deploy) without crashing the service. |

### Failure handling: three cases

| Failure | Action | Why |
|---|---|---|
| Invalid message (bad JSON or schema) | `reject(requeue=False)` → **dead-letter queue** | Retrying can never succeed. Keep it for inspection instead of losing it. |
| Processing failed, **database unreachable** | `nack(requeue=True)` + 2 s pause | Transient: the same message will succeed once the database is back |
| Processing failed, **database healthy** | `reject` → **dead-letter queue** | A *poison message* (a bug or unexpected data). Requeueing would fail forever and block every message behind it. |

The service tells cases 2 and 3 apart by **pinging the database** at failure time. It's a simple, explainable way to separate "the world is broken" from "this message is broken".

---

## 6. The sweeper: auto-resolve

```sql
UPDATE alerts
SET state = 'RESOLVED', resolved_at = now(), resolution = 'auto'
WHERE state IN ('OPEN', 'ACKNOWLEDGED')
  AND last_seen < now() - make_interval(secs => resolve_after_s + allowed_lateness_s)
RETURNING alert_id;
```

- **Wall clock against event time.** Silence produces no events, so event time stops moving when an emitter disappears. Only the wall clock (`now()`) keeps going, so it's the timer for silence (D12). `allowed_lateness_s` gives late data a chance to arrive before we give up.
- **One atomic statement, safe alongside the consumer.** If the consumer holds a row lock while updating `last_seen`, the `UPDATE` waits. Postgres (READ COMMITTED) then **re-checks the `WHERE` clause against the new row version**. An alert that just received fresh data is therefore *not* resolved. No application-level locking is needed.
- **Each alert uses its own `resolve_after_s`,** the rule snapshot stored on the alert.
- The sweeper also refreshes the `alerts_active{state}` gauge.

---

## 7. The API

| Endpoint | Notes |
|---|---|
| `GET /api/v1/alerts` | Filters: `state`, `severity`, `sensor_id` (matches inside the `sensor_ids` array), `freq_min_mhz` / `freq_max_mhz`; `limit` / `offset`; newest `last_seen` first |
| `GET /api/v1/alerts/{id}` | The alert plus contributing observations (newest first, capped at 500) and `observations_total` |
| `POST /api/v1/alerts/{id}/ack` | See the state table (§3) |
| `POST /api/v1/alerts/{id}/resolve` | See the state table (§3) |
| `GET /health` | 503 only if the database is down; reports broker status (while the broker is down, the API still serves and messages wait in the durable queue) |
| `GET /metrics` | HTTP metrics plus the metrics below |

**Metrics.**
- `alerts_events_consumed_total{event_type, outcome}`, where outcome is `applied`, `duplicate`, `stale`, `invalid` or `failed`
- `alerts_opened_total{rule_id, severity}`
- `alerts_resolved_total{reason}` (`auto` or `manual`)
- `alerts_active{state}` (a gauge)

---

## 8. Integration tests: proving the whole system (`tests/integration/`)

### How the environment is built (`conftest.py`)

1. **testcontainers** starts real `postgres:16-alpine` and `rabbitmq:3.13-alpine` containers, once per test session.
2. It creates `ingest_db` and `alerts_db`, then runs the **real Alembic migrations** as subprocesses, exactly as the containers will at startup. A broken migration therefore fails the tests.
3. **Both services run in-process,** with their lifespans started via `asgi-lifespan` (relay, consumer and sweeper all running). They talk to each other **only through the real RabbitMQ**.
4. Before each test, all tables are truncated, so tests are independent.
5. Timings are shortened (sweep every 0.5 s, lateness 0, `resolve_after_s = 2`) so the lifecycle completes in seconds.

### What's covered

| Test | Brief requirement |
|---|---|
| `test_persistent_emitter_opens_acks_and_auto_resolves` | Persistent emitter opens an alert (occurrences, peak, sensors correct); details include observations; **ack doesn't stop updates**; **dedup** (still one alert); **auto-resolve** after silence |
| `test_short_burst_does_not_open_alert` | A short burst must not open an alert |
| `test_background_noise_does_not_match` | Background traffic (weak, or out of band) triggers nothing; sensors are listed |
| `test_manual_resolve_then_new_match_opens_new_alert` | Manual resolve; ack on a resolved alert → 409; a new match after resolution opens a **new** alert |
| `test_disabled_rule_does_not_alert` | Rules can be disabled through the API (`PUT {"enabled": false}`) |
| `test_redelivered_event_is_not_double_counted` | At-least-once safety: duplicate and overlapping events |
| `test_health_reports_dependencies` | `/health` checks the database; `/metrics` responds |

### Waiting without fixed sleeps

The flow is asynchronous (HTTP → outbox → broker → consumer), so the tests **poll** with `wait_for(predicate, within_s=…)` instead of sleeping a fixed time. They pass as soon as the condition holds, and fail clearly if it never does. Fixed `sleep(5)` calls make tests both slow *and* flaky. Fixed sleeps are used only to assert that something does *not* happen (no alert after a burst).

**Result:** 41 tests (unit + integration) pass in about 55 s, including container startup.

---

## 9. Interview Q&A

**Q: RabbitMQ delivers a message twice. What happens?**
The second delivery inserts no new observation rows (primary key conflict), so `RETURNING` is empty, the outcome is `duplicate`, and nothing changes. It's tested.

**Q: The alert service crashes mid-processing?**
The transaction rolls back and the message was never acked, so RabbitMQ redelivers it when the service restarts. That's at-least-once delivery, and the processing is idempotent.

**Q: A malformed message arrives?**
It's rejected without requeue and lands in `alerts.conditions.dlq` for inspection. The queue keeps flowing.

**Q: How do you avoid the sweeper resolving an alert that just got new data?**
The sweeper is a single conditional `UPDATE`. If the consumer is updating the row, the `UPDATE` waits for its lock and then re-evaluates the condition against the new `last_seen` (Postgres READ COMMITTED semantics).

**Q: Why isn't auto-resolve done with event time?**
Because when an emitter disappears, no more events arrive, so event time stops advancing. The wall clock is the only thing that measures silence. Event time is still what's compared (`last_seen`); the wall clock is just the "now".

**Q: Why process messages one at a time? Isn't that slow?**
It removes all concurrency races in deduplication without locks. Each message is a few milliseconds of database work, so the throughput is far above this system's needs. To scale, you'd partition by signal (for example a consistent-hash exchange, or Kafka partitions keyed by sensor), giving parallelism across signals with ordering within each one.

**Q: Why a 409 for acknowledging a resolved alert, but a 200 for resolving it again?**
Resolve-again has the same intent and the same end state, so it's idempotent. Acknowledge-after-resolve contradicts the current state, so it's a conflict.
