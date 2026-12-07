# Walkthrough 02: The Ingest Service

This document explains how the ingest service works, end to end. It covers the request flow, the data model, validation, the condition state machine, the transactional outbox and the tests, with likely interview questions and short answers.

Decisions referenced: D8 (all-or-nothing), D9 (ingest tracks duration), D12 (time semantics), D13 (condition state in Postgres), D14 (signal identity), D17 (broker topology), D19 (rules file), D30 (outbox), D31 (no locking).

---

## 1. What the service does, in one picture

```
POST /api/v1/observations
        │
        ▼
 ┌──────────────────────┐   invalid → 422, nothing stored (all-or-nothing)
 │ 1. Validate (Pydantic)│──────────────────────────────────────────────►
 └──────────┬───────────┘
            ▼            ┌───────────────── ONE database transaction ─────────────────┐
 ┌──────────────────────┐│                                                             │
 │ 2. Insert observations││ 3. Upsert sensors   4. Evaluate rules   5. Write outbox     │
 └──────────────────────┘│    (last-seen)         (state machine)     events           │
                         └──────────────────────────────┬──────────────────────────────┘
                                                        ▼ COMMIT
                                               6. wake the relay
                                                        │
              ┌─────────────── background ──────────────┘
              ▼
   Outbox relay ── publish (confirms) ──► RabbitMQ rf.events ──► alerts.conditions queue
```

**Files.**

| File | Role |
|---|---|
| [`schemas.py`](../../services/ingest/src/rf_ingest/schemas.py) | API contract and validation rules |
| [`api.py`](../../services/ingest/src/rf_ingest/api.py) | HTTP endpoints |
| [`pipeline.py`](../../services/ingest/src/rf_ingest/pipeline.py) | The per-request transaction: store, evaluate, enqueue |
| [`evaluation.py`](../../services/ingest/src/rf_ingest/evaluation.py) | **Pure** rule logic and the condition state machine |
| [`outbox.py`](../../services/ingest/src/rf_ingest/outbox.py) | Relay: outbox → RabbitMQ; housekeeping |
| [`rules.py`](../../services/ingest/src/rf_ingest/rules.py) | Rule mapping and YAML seeding |
| [`models.py`](../../services/ingest/src/rf_ingest/models.py) + [`migrations/`](../../services/ingest/migrations) | Tables and their versioned creation |
| [`metrics.py`](../../services/ingest/src/rf_ingest/metrics.py) | Domain Prometheus metrics |
| [`main.py`](../../services/ingest/src/rf_ingest/main.py) | Startup/shutdown wiring, error format, `/health` |
| [`config/rules.yaml`](../../config/rules.yaml) | Initial rules |

---

## 2. Data model (`ingest_db`)

| Table | Holds | Key points |
|---|---|---|
| `observations` | Every accepted observation | `ts` = **event time** (from the sensor); `received_at` = processing time (debugging only). Indexes: `(sensor_id, ts)`, `ts`, `frequency_mhz` for the query endpoint. |
| `sensors` | One row per sensor | `first_seen` / `last_seen` are **event times**, maintained with `LEAST` / `GREATEST`, so a late batch can't move `last_seen` backwards. The location is updated only when the new data is newer. |
| `rules` | Rule configuration | A check constraint enforces `band_min < band_max` at the database level too (defense in depth). |
| `rule_conditions` | The condition state machine's memory, per (rule, sensor, frequency) | `first_ts`, `last_ts`, `confirmed`, `pending_observation_ids`. Deleted with its rule (`ON DELETE CASCADE`). |
| `outbox` | Events waiting to be published | `published_at IS NULL` means waiting. A **partial index** covers only waiting rows, exactly what the relay scans, so the index stays tiny. |

### Why Alembic migrations, and why written by hand

- **Alembic runs before the app starts** (in the container entrypoint): `alembic upgrade head` brings any database to the schema version the code expects.
- **The URL comes from `INGEST_DATABASE_URL`** (in `migrations/env.py`), never from `alembic.ini`, so no credentials live in the repo.
- **`0001_initial.py` was written by hand** rather than auto-generated. Every index and constraint is deliberate and reviewable.

---

## 3. Validation (`schemas.py`): the brief's rules in code

```python
class ObservationIn(_Strict):
    sensor_id: str = Field(min_length=1, max_length=64, pattern=ID_PATTERN)
    timestamp: AwareDatetime                # must carry a timezone
    frequency_mhz: float = Field(ge=1, le=6000)
    bandwidth_khz: float = Field(gt=0)
    power_dbm: float = Field(ge=-150, le=30)
    location: Location                      # lat ∈ [-90,90], lon ∈ [-180,180]
```

| Brief requirement | Implementation |
|---|---|
| All fields required | No defaults, so a missing field means 422 |
| `frequency_mhz` 1–6000 | `Field(ge=1, le=6000)` |
| `bandwidth_khz` positive | `Field(gt=0)` |
| `power_dbm` −150 to +30 | `Field(ge=-150, le=30)` |
| ISO-8601 **UTC** | `AwareDatetime` rejects naive timestamps; a validator rejects non-zero offsets (`+02:00`) |
| Clear error response | `{"error": "validation_failed", "message": "Request rejected; nothing was stored.", "detail": [{"loc": ["body", 2, "power_dbm"], "msg": "...", "type": "..."}]}` |

**Extra hardening, beyond the brief.**
- **`extra="forbid"`:** an unknown field like `"power_dB"` (a typo) is an error, not silently ignored.
- **`allow_inf_nan=False`:** `NaN` and `Infinity` aren't valid measurements.
- **Future-timestamp check:** a timestamp more than `INGEST_MAX_FUTURE_SKEW_S` (60 s) in the future is rejected, which protects the time logic from a sensor with a broken clock. It lives in the endpoint because it needs configuration and the current time.
- **Batch limits:** 1 to 1000 items, which bounds transaction size and memory.

### All-or-nothing, and readable errors

- **Rejection happens before any code runs.** The body is declared as `ObservationIn | list[ObservationIn]`, so FastAPI validates the *entire* body first and any invalid item rejects the whole request.
- **The union problem:** with a union, Pydantic reports errors against *both* alternatives (`["body", "ObservationIn", ...]` and `["body", "list[ObservationIn]", 3, ...]`), which is confusing.
- **The fix:** `clean_validation_errors()` keeps only the branch matching what the client sent (an object or an array) and strips the type name. The result is `["body", 3, "power_dbm"]`: item 3, field `power_dbm`.

**Interview Q:** *A sensor sends a batch where one item is bad; what happens?*
**A:** The whole batch is rejected with 422 and an error pointing at the exact item and field. Nothing is stored, so the sensor can fix the data and resend safely. Resending can't create duplicates, because nothing from the failed attempt was kept (D8).

---

## 4. The pipeline (`pipeline.py`): one transaction per request

```python
items = sorted(items, key=lambda o: o.timestamp)   # event-time order within the batch
ids = insert observations ... RETURNING id          # one round trip for the whole batch
upsert sensors
rules = enabled rules
events = evaluate(...)                               # may read/write rule_conditions
add events to outbox
COMMIT
```

- **Sorting by event time first** means a batch delivered out of order is processed in the correct order. Across batches, the state machine handles disorder (§5).
- **Bulk insert with `RETURNING id`:** SQLAlchemy sends the whole batch efficiently and gets back the generated IDs, which travel in the events (`observation_id`) so the alert service can deduplicate.
- **Sensor upsert** (`INSERT … ON CONFLICT DO UPDATE`): create the sensor if it's new, otherwise update it, in one statement with no race between "check" and "insert".
- **Everything is one transaction.** If anything fails, from a database error to a bug, the rollback discards *all* of it: observations, condition changes and outbox events. The request then returns 500 and the client can retry safely.

### Grouping match events

After a condition is confirmed, every further match must update the alert. Instead of one message per observation, matches are **grouped per condition per request**: a batch with 50 matches for one signal produces **one** `condition.match` event carrying 50 observation copies. Fewer, larger messages mean less broker overhead.

---

## 5. The heart: the condition state machine (`evaluation.py`)

**It's pure**: no database, no network, no clock. Given the previous state and one observation, it returns the new state and an action. That makes it trivially unit-testable; all the brief's timing scenarios are tested in milliseconds.

### Step 1: does the observation match?

```python
def matches(rule, frequency_mhz, power_dbm):
    return rule.band_min_mhz <= frequency_mhz <= rule.band_max_mhz and power_dbm > rule.threshold_dbm
```

The band edges are inclusive. Power must be *strictly above* the threshold, as the brief says.

### Step 2: which condition does it belong to? (signal identity, D14)

Conditions are looked up by **(rule, sensor)**, and then the one **closest in frequency within `freq_tolerance_mhz`** (0.1 MHz) is chosen.
- **Why compare against a tolerance instead of rounding?** Rounding to fixed buckets splits near-identical frequencies at bucket edges (2437.049 and 2437.051 would land in different buckets).

### Step 3: advance the state

```
                 match                  last_ts − first_ts ≥ min_duration_s
   (no state) ─────────► PENDING ─────────────────────────────────────────► CONFIRMED
                          ▲   │                                                │
                          │   └─ gap > max_gap_s ──┐   ┌── gap > max_gap_s ───┘
                          └────────────────────────┴───┘   (start a new run)
```

| Situation (event time) | Result | Action |
|---|---|---|
| No condition yet | New PENDING run `[t, t]` | `PENDING`, or `CONFIRMED` if `min_duration_s == 0` |
| `t` older than `last_ts − allowed_lateness_s` (30 s) | State unchanged | `LATE`: stored but not evaluated; metric `ingest_late_observations_total` |
| `t` later than `last_ts + max_gap_s` (5 s) | **Reset**: new PENDING run `[t, t]` | `PENDING` |
| Within the run, not yet confirmed | `first = min(first, t)`, `last = max(last, t)`; once `last − first ≥ min_duration_s` → confirmed | `PENDING` or `CONFIRMED` |
| Within the run, already confirmed | Extend `first` / `last` | `MATCH` |

**How the brief's requirements map onto this.**
- **"A short burst must not open an alert":** a 3-second burst never reaches `min_duration_s = 10`.
- **"Two bursts don't add up":** a silence longer than `max_gap_s` resets the run. Without this, bursts at 0–3 s and 11–14 s would look like a 14-second signal.
- **"A new match after resolution opens a new alert" (and must persist again):** a confirmed condition also resets after a gap, so a new run has to last `min_duration_s` again. That's re-arming.
- **"Use event time; explain late / out-of-order":**
  - All comparisons use observation timestamps.
  - `min` / `max` aggregation is **order-independent**; the test feeds a shuffled sequence and gets the same result.
  - Data older than the lateness window is kept in the database (no data loss) but can't change state, because by then a decision may already have been published.

### Step 4: emit events

| Action | Event published |
|---|---|
| `CONFIRMED` | `condition.confirmed` carrying **all observations collected while pending** (the evidence for the alert). The pending list is then cleared. |
| `MATCH` | `condition.match` (grouped per condition per request) |
| `PENDING`, `LATE` | Nothing; the state is saved for later |

**Interview Q:** *Why keep this logic pure?*
**A:** The hardest requirements are about time. A pure function can be tested exhaustively and deterministically (exact timestamps, shuffled order, edge cases) without a database or `sleep()`. The database layer just loads and saves the state around it.

---

## 6. The transactional outbox (`outbox.py`): reliable publishing (D30)

### The problem it solves

Writing to Postgres and publishing to RabbitMQ are two separate systems. If we commit and then crash before publishing, the event is lost and the alert never opens. If we publish and then the commit fails, we've announced something that doesn't exist.

### The solution

1. Events are **rows in the same transaction** as the data, so they commit or roll back together.
2. A background **relay** publishes committed rows and marks them `published_at`.

### Relay details, and why each one matters

| Detail | Why |
|---|---|
| Woken by `notify()` right after each commit, plus a 1-second poll | Low latency normally; the poll is a safety net (e.g. after an outage) |
| `SELECT … ORDER BY id … FOR UPDATE SKIP LOCKED LIMIT 100` | Publishes in creation order. `SKIP LOCKED` lets several replicas relay at once without taking the same rows. |
| `publisher_confirms=True` | `publish()` returns only once RabbitMQ has stored the message. Without confirms, a message can vanish if the broker dies mid-flight. |
| `delivery_mode=PERSISTENT` | The message is written to disk, so it survives a broker restart (together with the durable queue) |
| `mandatory=True` | If no queue is bound, the publish *fails* (and is retried) instead of being silently dropped |
| `message_id = event_id` | Traceable across both services' logs |
| Exponential backoff (1 → 2 → 4 … 30 s) on failure | Doesn't hammer a recovering broker; the relay never crashes |
| A failure midway rolls back the marks | Already-sent rows get re-sent later: **at-least-once delivery**. The alert service is idempotent, so that's safe. |
| Housekeeping every 60 s | Deletes published rows older than 1 h and conditions idle for over 1 h, so the tables stay small |

### Shared topology (`rf_common/broker.py`)

Both services declare the **same** exchange, queue, dead-letter exchange and dead-letter queue on connect. Declarations are idempotent, so whichever service starts first creates them. Events published before the alert service ever started wait safely in the durable queue.

### Health semantics

`/health` returns:

```json
{"status": "ok", "checks": {"database": true, "broker": true, "outbox_backlog": 0}}
```

- **Only the database decides the HTTP status (200 or 503).** If RabbitMQ is down, ingest still accepts and stores data; events queue in the outbox. So the service is *ready*, just *degraded*, and it reports `broker: false` with a growing `outbox_backlog`.
- **Why this matters:** an orchestrator or the deploy smoke test shouldn't kill or roll back a healthy ingest service because of a broker outage.

**Interview Q:** *What happens if RabbitMQ goes down for 10 minutes?*
**A:** Ingest keeps returning 201. Observations and condition state are stored, and events accumulate in the outbox (visible as the `ingest_outbox_backlog` metric and in `/health`). The relay retries with backoff, and when RabbitMQ returns it drains the backlog in order. No data or events are lost. Alerts are delayed, not missed.

---

## 7. Rules: YAML seeding and the API (`rules.py`, `api.py`)

- **Startup.** `config/rules.yaml` is read with `yaml.safe_load` (never `yaml.load`, which can build arbitrary Python objects from tagged YAML, a code-execution risk). It's validated with the *same* `RuleCreate` schema as the API, so an invalid file **stops startup** with a clear error.
- **Seed if missing.** `INSERT … ON CONFLICT (rule_id) DO NOTHING`: existing rules are never overwritten, so API edits survive the restart every deploy causes (D19).
- **Blocking I/O off the event loop.** Reading the file is blocking, so it runs in a worker thread (`asyncio.to_thread`). The linter's `ASYNC` rules flagged the first version.

**The API.**

| Endpoint | Behavior |
|---|---|
| `GET /rules` | All rules |
| `POST /rules` | Create; **409** if `rule_id` exists; `type` must be `power_threshold` (others → 422, D15) |
| `PUT /rules/{id}` | **Partial update**: send only the changed fields, e.g. `{"enabled": false}`. The merged rule is re-validated as a whole, so `band.min < band.max` still holds. **404** if missing. |
| `DELETE /rules/{id}` | **204**. Pending conditions are deleted with the rule (cascade). Alerts already open in the alert service are untouched and auto-resolve normally. |

**Rule edits take effect on the next request.** Enabled rules are read inside each ingest transaction, so there's no cache to invalidate.

---

## 8. Query endpoints

- **`GET /api/v1/observations`:** filters `sensor_id`, `freq_min_mhz` / `freq_max_mhz`, `start` (inclusive) / `end` (exclusive, event time). Pagination with `limit` (1–1000, default 100) and `offset`. Newest first. Inverted ranges return 422.
- **`GET /api/v1/sensors`:** each sensor with `first_seen`, `last_seen` (event time) and last known location.

---

## 9. Metrics (`metrics.py`)

| Metric | Type | Meaning |
|---|---|---|
| `ingest_observations_ingested_total{sensor_id}` | counter | Stored observations per sensor |
| `ingest_requests_rejected_total` | counter | Requests rejected by validation |
| `ingest_late_observations_total{rule_id}` | counter | Too late to affect state |
| `ingest_conditions_confirmed_total{rule_id}` | counter | Conditions that persisted long enough |
| `ingest_events_published_total{routing_key}` | counter | Events delivered to RabbitMQ |
| `ingest_publish_failures_total` | counter | Relay failures (broker trouble) |
| `ingest_outbox_backlog` | gauge | Events waiting to be published |

Plus automatic HTTP metrics (requests and latency per route).

**Label cardinality.** `sensor_id` as a label is acceptable because the fleet size is bounded (tens or hundreds of sensors). We'd never label by observation ID or timestamp, which would create one time series per value.

---

## 10. Tests

| File | What it proves |
|---|---|
| `tests/test_evaluation.py` | The brief's timing scenarios: persistent → confirms at exactly `min_duration_s`; short burst → never; two bursts across a gap → never; re-arming after a gap; shuffled order → same result; late → ignored; `min_duration_s = 0` → immediate; tolerance-based condition matching |
| `tests/test_validation.py` | Every range and format rule, every required field, UTC enforcement, future timestamps, unknown fields, empty batch, **batch all-or-nothing with the exact error location**, invalid rules (inverted band, unimplemented type) |

**How the validation tests prove "nothing was stored".** The database is replaced by a stub whose session **fails the test if it's used at all**. So every 422 is proven to happen *before* any database work.

*(Learned while writing these: FastAPI resolves dependencies, such as opening the session, **before** validating the body. The first stub raised as soon as a session was opened and produced 500s. The fix was a stub that fails on use, not on open. It's a real example for `AI_USAGE.md`.)*

**Still to come.** Integration tests with testcontainers (real Postgres + RabbitMQ): POST observations → condition confirmed → event in the queue. They need Docker running.

---

## 11. Known limitations (also in DECISIONS.md)

- **No locking per (rule, sensor) (D31):** concurrent overlapping requests from the same sensor could create a duplicate pending condition. The impact is limited to duplicate events, which the alert service deduplicates.
- **Late data beyond the lateness window** is stored but never evaluated, a deliberate trade-off for not reopening decisions already published.
- **Rules are read per request.** Simple and always fresh; at very high request rates, a short-lived cache would cut database reads.
