# Architecture

## 1. Components

```mermaid
flowchart LR
    SIM[rf-simulator / sensors] -->|HTTP :80| NGX[Nginx]
    OP[operator] -->|HTTP :80| NGX
    NGX -->|/api/v1/alerts*, /alerts/*| AL[alerts service]
    NGX -->|everything else| IN[ingest service]
    IN -->|SQL, one transaction| IDB[(ingest_db)]
    IN -->|outbox relay, confirms| MQ{{RabbitMQ<br/>exchange rf.events}}
    MQ -->|queue alerts.conditions| AL
    MQ -.->|rejected messages| DLQ[(alerts.conditions.dlq)]
    AL -->|SQL| ADB[(alerts_db)]
    subgraph Postgres 16
      IDB
      ADB
    end
```

| Component | Responsibility | Owns |
|---|---|---|
| **Nginx** | The single public entry point (port 80). Routes requests by path, sets forwarded headers, limits request body size | none |
| **ingest** (FastAPI) | Validates observations (all-or-nothing batches), stores them, tracks sensors, rule CRUD, evaluates `power_threshold` rules including duration, writes domain events to an outbox, and a relay publishes them | `ingest_db` |
| **alerts** (FastAPI + consumer + sweeper) | Consumes condition events, opens and deduplicates alerts, ack/resolve API, auto-resolves silent alerts | `alerts_db` |
| **RabbitMQ** | Durable topic exchange `rf.events`, durable queue `alerts.conditions` with a dead-letter exchange and queue | messages in flight |
| **Postgres** | One server, one database and one role per service. Neither service can reach the other's data | both DBs |
| **rf_common** | Shared library: the event contract (`ConditionEvent`, a versioned Pydantic model), logging, DB and broker helpers | none |

## 2. Data flow: from observation to alert

1. **Receive.** `POST /api/v1/observations` takes one observation or a batch. Pydantic checks types and ranges: frequency 1–6000 MHz, power -150 to +30 dBm, bandwidth > 0, lat/lon, and timestamps that are ISO-8601 UTC. Any invalid item rejects the whole batch with a 422 and stores nothing. Timestamps more than 60 s in the future are also rejected.
2. **Store and evaluate, in one DB transaction.**
   - The observations are inserted.
   - Sensors are upserted, updating last location and first/last seen.
   - For each enabled rule, each matching observation is applied to a *condition*: an open run of matches for that (rule, sensor, frequency within ±0.1 MHz). Conditions are kept in `rule_conditions`.
   - The logic is order-independent, because it keeps the min and max of event time.
   - A gap longer than `max_gap_s` (5 s) starts a new condition. Data older than `allowed_lateness_s` (30 s) is ignored for evaluation.
   - When `last_ts - first_ts >= min_duration_s`, the condition is **confirmed** and a `condition.confirmed` event is written to the `outbox` table, carrying all the pending observations.
   - After that, each request that adds matches to a confirmed condition writes one `condition.match` event.
3. **Publish.** The outbox relay, a background task in ingest, takes unpublished rows with `FOR UPDATE SKIP LOCKED` and publishes them as persistent messages. It uses `mandatory=True` and waits for publisher confirms, and only then marks each row published. If the broker is down, rows wait and are retried with backoff. This is the transactional outbox (D30): an observation can never be stored without its event, or the other way round.
4. **Consume.** The alerts consumer handles one message at a time (prefetch 20) and acks only after its DB transaction commits.
   - An unparseable message is rejected to the DLQ.
   - A processing error while the DB is reachable means a poison message, so it goes to the DLQ.
   - A processing error while the DB is down means a transient failure, so it is requeued.
5. **Apply.**
   - Find the active alert (OPEN or ACKNOWLEDGED) with the same rule and sensor whose frequency is within tolerance, locking its row. If there is none, create an OPEN alert.
   - Insert the observation copies with `ON CONFLICT DO NOTHING`, then update `occurrences`, `last_seen` and `peak_power_dbm` from the rows that were *actually* inserted. A redelivered event therefore changes nothing: delivery is at-least-once, and processing is idempotent.
   - A stale event can't reopen a resolved alert.
6. **Lifecycle.**
   - ACKNOWLEDGED alerts keep receiving updates.
   - Every 5 s the sweeper runs one `UPDATE` that resolves active alerts whose `last_seen` is older than `resolve_after_s` + `allowed_lateness_s` (`resolution = auto`).
   - Manual resolve sets `resolution = manual`. Matches after a resolve open a **new** alert.

```mermaid
stateDiagram-v2
    [*] --> OPEN: condition.confirmed
    OPEN --> OPEN: condition.match (dedup, occurrences++)
    OPEN --> ACKNOWLEDGED: POST /ack
    ACKNOWLEDGED --> ACKNOWLEDGED: condition.match (still updated)
    OPEN --> RESOLVED: silence > resolve_after_s (auto) / POST /resolve
    ACKNOWLEDGED --> RESOLVED: silence > resolve_after_s (auto) / POST /resolve
    RESOLVED --> [*]
```

### Event contract (`rf_common.events.ConditionEvent`, `schema_version = 1`)

```
event_id (UUID), event_type (condition.confirmed | condition.match), produced_at,
rule {rule_id, name, type, severity, resolve_after_s},          <- snapshot at evaluation time
sensor_id, frequency_mhz,
observations [{observation_id, sensor_id, timestamp, frequency_mhz, bandwidth_khz, power_dbm, lat, lon}, ...]
```

Events carry everything the alert service needs: a rule snapshot and copies of the observations. The alert service therefore never queries ingest, and later rule edits don't rewrite existing alerts (D10).

## 3. Data model

**ingest_db**

| Table | Key columns | Notes |
|---|---|---|
| `observations` | `id` (bigserial), `sensor_id`, `ts`, `frequency_mhz`, `bandwidth_khz`, `power_dbm`, `lat`, `lon`, `received_at` | Indexes on (sensor_id, ts) and (ts), plus a frequency index for queries |
| `sensors` | `sensor_id` PK, `first_seen`, `last_seen`, `last_lat`, `last_lon` | Upserted per batch; location is updated only by newer data |
| `rules` | `rule_id` PK, `name`, `type`, `band_min_mhz` < `band_max_mhz` (CHECK), `threshold_dbm`, `min_duration_s`, `resolve_after_s`, `severity`, `enabled` | Seeded from `config/rules.yaml` if missing |
| `rule_conditions` | `id`, `rule_id`, `sensor_id`, `frequency_mhz`, `first_ts`, `last_ts`, `confirmed`, `pending_observation_ids` | Duration-tracking state; idle rows are cleaned up hourly |
| `outbox` | `id`, `event_id`, `routing_key`, `payload` (JSONB), `created_at`, `published_at` | Partial index on unpublished rows; published rows are deleted after 1 h |

**alerts_db**

| Table | Key columns | Notes |
|---|---|---|
| `alerts` | `alert_id` PK, `rule_id`, `rule_name`, `state` (CHECK), `severity`, `sensor_id`, `frequency_mhz`, `sensor_ids[]`, `first_seen`, `last_seen`, `occurrences`, `peak_power_dbm`, `resolve_after_s`, `created_at`, `acknowledged_at`, `resolved_at`, `resolution` | Indexes on (rule_id, sensor_id, state) for dedup lookups and (state, last_seen) for the sweeper |
| `alert_observations` | PK (`alert_id`, `observation_id`), plus the observation fields | Contributing observations. The composite PK is what makes processing idempotent |

Schemas are managed by **Alembic**. Migrations run in the container entrypoint before the app starts.

## 4. Deployment topology

```mermaid
flowchart TB
    DEV[developer] -->|PR feature → dev → main| GH[GitHub]
    GH -->|ci.yml: ruff + pytest| GH
    GH -->|deploy.yml: build| GHCR[(GHCR<br/>rf-ingest:SHA<br/>rf-alerts:SHA)]
    GH -->|SSH :22: compose files + .env, pull, up -d| VM
    GH -->|smoke test :80| VM
    subgraph AWS eu-central-1
      subgraph VM[EC2 t3.micro · Ubuntu 24.04 · Elastic IP · SG: 22, 80]
        direction LR
        N[nginx :80] --> I[ingest]
        N --> A[alerts]
        I --> P[(postgres<br/>volume pgdata)]
        A --> P
        I --> R[(rabbitmq<br/>volume rabbitmq-data)]
        R --> A
      end
    end
    VM -->|docker pull| GHCR
```

- **VM:** defined in Terraform (`infra/terraform`) and provisioned by cloud-init:
  - Docker, plus container logs capped at 10 MB × 3 and journald capped at 100 MB
  - 2 GB of swap
  - SSH with keys only and no root login
  - `rf.service`, a systemd unit that runs `docker compose up -d` at boot
- **Containers:** everything has `restart: unless-stopped`, a memory limit and a healthcheck.
  - Startup order is gated by health: Postgres and RabbitMQ come up first, then the services, then Nginx.
  - Only Nginx publishes a port. Postgres and RabbitMQ are reachable only on the internal Docker network.
  - The images are multi-stage `python:3.12-slim` builds that run as UID 10001.
- **Secrets:** they live in GitHub Secrets. The deploy job writes them to `/opt/rf/.env` (mode 600). They are never in git or in images.

## 5. Nginx routing

| Path | Upstream |
|---|---|
| `/api/v1/alerts*` | alerts:8000 |
| `/alerts/health`, `/alerts/metrics` | alerts:8000 `/health`, `/metrics` |
| `/ingest/health`, `/ingest/metrics` | ingest:8000 `/health`, `/metrics` |
| `/nginx-health` | answered by Nginx itself |
| everything else (`/api/v1/observations`, `/sensors`, `/rules`, `/docs`, `/health`, `/metrics`) | ingest:8000 |

## 6. Failure behaviour

| Failure | Effect | Recovery |
|---|---|---|
| RabbitMQ down | Ingest keeps accepting data; events pile up in the outbox (visible in `ingest_outbox_backlog` and `/health`) | The relay reconnects and drains the backlog in order; no events are lost |
| Alert service down | Messages wait in the durable queue | Consumed when the service is back |
| Postgres down | `/health` returns 503; ingest returns errors; the consumer requeues messages | Recovers automatically when Postgres returns |
| Poison message | Rejected to `alerts.conditions.dlq` instead of blocking the queue | Inspect it and replay manually |
| Duplicate delivery | No double counting (composite PK, inserted-rows-only aggregates) | none needed |
| VM reboot | systemd and `restart: unless-stopped` bring the stack back; data is kept in volumes | automatic |
| Bad release | Smoke test fails the deploy job | Revert commit, or redeploy the previous SHA (README → Rollback) |
