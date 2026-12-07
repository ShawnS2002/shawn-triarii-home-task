# Decisions

This file records every key design decision in a lightweight ADR (Architecture Decision Record) format:
**context → options considered → decision → why → trade-offs / consequences**.

The sections "Not production-ready" and "With more time" are at the end.

---

## D1. Web framework: FastAPI

**Context.** We need two HTTP services (ingest and alerts) with strict input validation (value ranges, required fields, ISO-8601 UTC timestamps), JSON APIs, and a background message-broker consumer that runs in the same process as the HTTP server.

**Options considered.**

| Option | Model | Strengths | Weaknesses |
|---|---|---|---|
| **FastAPI** | Async (ASGI) | Declarative validation via Pydantic, automatic 422 errors, auto-generated OpenAPI/Swagger docs, native async for broker I/O | Not "batteries included" (we choose our own DB layer); async/await is a concept to understand |
| Flask | Sync (WSGI) | Minimal, extremely well known | Needs a separate validation library (e.g. marshmallow), no auto docs, async support added later, awkward to run a background consumer |
| Django + DRF | Sync (async partial) | ORM, migrations, admin, auth built in | Heavy and opinionated; most of its features (admin, templates) are irrelevant here |

**Decision.** FastAPI.

**Why.**
- **Validation is the core of ingest.** With Pydantic, the observation schema *is* the validation, e.g. `frequency_mhz: float = Field(ge=1, le=6000)`. Invalid input gets a precise, machine-readable error without extra hand-written code.
- **Async fits the architecture.** Each service talks to Postgres and RabbitMQ over the network. Under async, the event loop serves other requests while one waits on I/O, and the broker consumer runs as a background task in the same process.
- **Self-documenting API.** `/docs` gives an interactive Swagger UI for the whole API, which is useful for reviewers and the demo.

**Trade-offs.**
- Async code requires async-compatible libraries throughout: an async DB driver and an async AMQP client. A blocking call inside an async handler stalls the whole event loop.
- FastAPI has no built-in ORM or migrations, so we pick our own (separate decision).

**Key concepts.**
- **ASGI vs WSGI:** WSGI handles one request per worker thread at a time. ASGI lets one process interleave many requests while each waits on I/O.
- **Pydantic:** turns type hints into runtime validation and serialization.

---

## D2. Database: PostgreSQL

**Context.** We store observations (high-volume time-series), rules (small config), alerts (lifecycle state) and the link between an alert and its contributing observations. Required queries are range queries: by sensor, frequency range and time range. Alert updates must be consistent when events arrive concurrently. Data must persist across restarts.

**Options considered.**

| Option | Type | Strengths | Weaknesses |
|---|---|---|---|
| **PostgreSQL** | Relational (SQL) | Relationships and foreign keys, B-tree indexes for range queries, ACID transactions and row locks, industry standard | A server to run (trivial in compose) |
| TimescaleDB | Postgres + time-series extension | Hypertables (automatic time partitioning), retention, compression | Extra concept; benefits only show at scale |
| MongoDB | Document store | Schema-flexible; JSON fits naturally | Relations (alert → observations) and multi-document atomic updates are less natural; our schema is fixed anyway |
| SQLite | Embedded file | Zero setup | Two containers can't safely share one file; no network "connectivity" to health-check |

**Decision.** PostgreSQL.

**Why.**
- **The data is relational.** Rule → alerts → contributing observations is a textbook relational model.
- **Range queries are indexable.** Composite indexes such as `(sensor_id, timestamp)` and `(frequency_mhz)` serve the query endpoint efficiently.
- **Correctness under concurrency.** Deduplication ("update the existing OPEN/ACK alert instead of creating a new one") is a read-modify-write. Transactions with `SELECT … FOR UPDATE` (row lock) or a partial unique index prevent two concurrent events from creating duplicate alerts.
- **Operational familiarity.** It's the default relational database in most organizations, with a well-understood backup, monitoring and HA story.

**Trade-offs.**
- Observations grow without bound. At real scale we would partition by time (native partitioning or TimescaleDB) and add a retention policy. This is noted under "With more time".

---

## D3. Message broker: RabbitMQ

**Context.** The brief requires the ingest service (which validates and evaluates rules) and the alert service (which manages the alert lifecycle) to communicate **asynchronously** through a broker. Asynchronous here means the producer publishes and moves on, and the consumer processes in its own time. If the consumer is down, messages wait in the broker instead of being lost.

**Options considered.**

| Option | Model | Strengths | Weaknesses |
|---|---|---|---|
| **RabbitMQ** | Message broker (AMQP 0-9-1) | Durable queues, per-message acks and redelivery, dead-letter queues, flexible routing, management UI | About 100–150 MB RAM; more concepts (exchange, queue, binding, prefetch) |
| Redis Streams | In-memory store with an append-only log | Very light and fast; consumer groups and acks | Durability depends on persistence config (AOF/RDB); no built-in dead-lettering; a data store first, broker second |
| Apache Kafka | Distributed partitioned log | Per-partition ordering, replay, very high throughput | Heavy (JVM, 1 GB+ RAM) for a small VM; operationally complex; overkill at this scale |
| NATS JetStream | Lightweight broker with persistence | Very fast, small footprint | Less widely known; more to explain |

**Decision.** RabbitMQ.

**Why.**
- **Purpose-built delivery guarantees.** A message is removed only when the consumer **acks** it *after* successfully processing it. If the alert service crashes mid-processing, the message is redelivered. This is *at-least-once* delivery.
- **Survives restarts.** A durable queue plus persistent messages (`delivery_mode=2`) survive a broker restart.
- **Poison-message handling.** A message that repeatedly fails can be routed to a dead-letter queue instead of blocking the queue forever.
- **Right-sized.** It handles our volume easily, is light enough for a small VM, and its management UI makes the data flow visible.

**Consequences.**
- **At-least-once means duplicates are possible.** The alert service must be **idempotent**, meaning that processing the same event twice must not double-count. We design for this explicitly.
- **Ordering is not guaranteed** once redelivery or multiple consumers are involved. This is one more reason the alert logic uses observation *event time*, not arrival order.

**Key concepts.**
- **Producer → exchange → (binding) → queue → consumer.**
- **ack / nack:** the consumer tells the broker a message was processed successfully, or that it failed.
- **prefetch (QoS):** how many unacked messages a consumer may hold at once.
- **Kafka is the scaling path:** if sensor volume grew by orders of magnitude, Kafka partitioned by `sensor_id` would give ordering and replay. That would be a documented future change.

---

## D4. VM platform: AWS EC2 (Ubuntu 24.04 LTS)

**Context.** The service must run containerized on a Linux VM. The VM must be defined as code and reproducible, and the CI/CD pipeline must deploy to it automatically. The brief warns that a *local* VM isn't reachable from cloud-hosted CI runners.

**Options considered.**

| Option | Reachability from CI | Strengths | Weaknesses |
|---|---|---|---|
| **AWS EC2** | Public IP → deploy over SSH from GitHub Actions | Realistic production setup; Terraform provisions the VM and firewall as code; the reviewer can hit it live | Needs an AWS account; about 1 GB RAM on small instances; costs if left running; SSH must be reachable by CI |
| GCP e2-micro | Same as AWS | Always-free tier in some regions | Same trade-offs; slightly clunkier setup |
| Local VM (Vagrant + VirtualBox) | Not reachable; needs a self-hosted runner inside the VM (outbound-only) | Free, no cloud account | VirtualBox next to WSL2/Hyper-V on Windows is flaky; laptop must be on; self-hosted runners on public repos are a security risk |

**Decision.** AWS EC2 running Ubuntu 24.04 LTS, provisioned with Terraform, with first-boot setup through cloud-init.

**Why.**
- **Closest to how real services run.** A cloud VM with infrastructure as code, a firewall (security group) and a deploy pipeline is how this would be done in practice.
- **Simple, standard CI reachability.** GitHub Actions deploys over SSH using a key stored in GitHub Secrets. This is automated (not a manual SSH step), so it meets the requirement.
- **Fully reproducible.** `terraform apply` recreates the whole environment from the repo.

**Trade-offs and mitigations.**
- *Small instance RAM.* Keep the stack lean and add a swap file during provisioning.
- *SSH exposed for CI.* Key-only auth (no passwords), restricted security group, and a dedicated deploy key. Alternatives (self-hosted runner, AWS SSM, Tailscale) are noted under "With more time".
- *Cost.* Document `terraform destroy` for teardown.

---

## D5. Deploy mechanism: GitHub Actions over SSH

**Context.** After a successful build, the pipeline must deploy the exact image (tagged with the commit SHA) to the VM automatically, with no manual SSH steps.

**Options considered.**

| Option | How CI reaches the VM | Strengths | Weaknesses |
|---|---|---|---|
| **SSH + GitHub Secrets** | Runner SSHes in with a private key stored as an encrypted secret | Simple, universal, easy to debug and explain | Port 22 must be reachable by GitHub-hosted runners, whose IP ranges are large and change, so in practice it's open to the internet |
| AWS SSM Run Command + GitHub OIDC | SSM agent on the VM keeps an outbound connection to AWS; CI authenticates to AWS with short-lived OIDC credentials | No inbound ports at all; no long-lived credentials in GitHub | IAM roles, OIDC provider and trust policy to build; asynchronous command results to poll; about +30–45 min |
| Self-hosted runner on the VM | Runner pulls jobs outbound | No inbound ports | Uses RAM on a small VM; runner registration to automate; dangerous on public repos (untrusted PR code runs on your machine) |

**Decision.** SSH from GitHub Actions, with the private key in GitHub Secrets.

**Why.** It meets the requirement ("automatic, no manual SSH steps") with the fewest moving parts. Within a 4-hour limit, a simple pipeline that works beats a sophisticated one that doesn't.

**Mitigations.**
- Key-only authentication. Password login is disabled by default on Ubuntu cloud images.
- A dedicated deploy key used only by CI, never a personal key.
- The security group opens only 22 (SSH) and 80 (HTTP); nothing else is reachable.
- The deploy user only needs to run Docker Compose in the app directory.

**With more time.** Switch to SSM + OIDC so port 22 can be closed entirely and no long-lived credential lives in GitHub.

**Key concepts.**
- **GitHub Secrets:** encrypted values injected into a job at runtime and masked in logs.
- **OIDC federation:** GitHub issues a signed, short-lived identity token that a cloud provider trusts and exchanges for temporary credentials.

---

## D6. VM provisioning: Terraform + cloud-init

**Context.** The VM and its setup must be defined as code and reproducible from the README with minimal manual steps. Services must start on boot, only the needed ports may be exposed, and logs must be bounded.

**Options considered.**

| Option | Strengths | Weaknesses |
|---|---|---|
| **Terraform + cloud-init** | Clear split: Terraform creates the cloud resources, cloud-init configures the OS on first boot. Two tools, both standard. | cloud-init runs only once, so changing the setup means recreating the VM |
| Terraform + Ansible | Idempotent playbooks that can be re-run to correct drift; strong configuration-management story | Extra tool, syntax and inventory; about +30 min |
| Terraform `remote-exec` | No extra tool | HashiCorp documents provisioners as a last resort: brittle and not idempotent |

**Decision.** Terraform for AWS resources, cloud-init for OS configuration.

**Who does what.**
- **Terraform (declarative: describe the desired end state, Terraform computes the changes):**
  - the EC2 instance, running Ubuntu 24.04 LTS (AMI looked up dynamically)
  - a security group allowing only 22 and 80 in
  - a key pair
  - an Elastic IP, so the address is stable across stop and start
- **cloud-init (runs once at first boot):**
  - install Docker Engine and the Compose plugin
  - configure Docker's log rotation (bounded logs)
  - add a swap file (small-RAM instance)
  - create the app directory
  - install a systemd unit so the stack starts on every boot

**Why.** This is the *immutable infrastructure* pattern: servers aren't patched by hand. You change the definition and recreate. That makes the environment reproducible by construction, which is exactly what the brief asks for.

**Trade-off.** Changing the VM's setup means recreating the VM (`terraform apply -replace=…`). Application changes don't need that, because they flow through the CI/CD pipeline as new images.

**Key concepts.**
- **Terraform state:** a file mapping the code to real resources. It's kept locally here; a team would use a remote backend (S3 plus locking).
- **user-data:** the script passed to the instance at launch and executed by cloud-init.

---

## D7. Reverse proxy: Nginx

**Context.** The compose stack needs a reverse proxy: one public entry point that routes requests to the two internal services, so the services themselves are never exposed directly.

**Options considered.**

| Option | Strengths | Weaknesses |
|---|---|---|
| **Nginx** | Industry standard; simple path-based routing; request-size limits and timeouts; universally known | Somewhat verbose config; manual TLS |
| Caddy | Minimal config; automatic HTTPS via Let's Encrypt | Automatic TLS requires a domain (we have none); less familiar |
| Traefik | Discovers services from Docker labels automatically | More concepts (entrypoints, routers, middlewares) for 2 fixed backends |

**Decision.** Nginx.

**Routing.**
- `/api/v1/alerts*` → alert service.
- `/api/v1/observations*`, `/api/v1/sensors`, `/api/v1/rules*` → ingest service.
- Each service's `/health` and `/metrics` are exposed under a per-service prefix (detailed in ARCHITECTURE.md).

Only Nginx publishes a host port (80). Postgres, RabbitMQ and the services live on an internal Docker network.

**Trade-off.** Plain HTTP only, because there's no domain for a certificate. See "Not production-ready".

---

## D8. Batch validation: all-or-nothing

**Context.** `POST /api/v1/observations` accepts a single observation or an array. The brief asks us to decide whether an invalid item rejects the whole batch or only itself, and to document the choice.

**Options considered.**

| Option | Behaviour | Strengths | Weaknesses |
|---|---|---|---|
| **All-or-nothing** | Any invalid item → `422`, nothing stored | Atomic, simple contract; FastAPI/Pydantic validates the whole body before our code runs (no hand-written validation); retries are always safe | One bad reading causes the whole batch to be lost; a persistently faulty sender keeps failing |
| Partial accept | Store valid items; report each rejected item with index and errors (`200` / `207` / `422`) | No good data lost; per-item rejection metrics | Manual per-item validation (~30–40 lines); naive client retries duplicate the accepted items unless ingest is idempotent; more tests |

**Decision.** All-or-nothing.

**Why.**
- **A simple, predictable contract.** A request either fully succeeds or fully fails. The client never has to reconcile a partial result.
- **Retries are safe.** A rejected batch stored nothing, so resending it after fixing the data can't create duplicates.
- **Least code, strongest guarantees.** The body is declared as `Observation | list[Observation]`. FastAPI validates every item before the handler runs and returns a precise error location, e.g. `["body", 3, "power_dbm"]`, which tells the client exactly which item and field failed.
- **The whole batch is written in one database transaction,** so a mid-write failure (e.g. a DB error) also leaves nothing behind. All-or-nothing holds for infrastructure errors too, not just validation errors.

**Trade-off (accepted knowingly).** One malformed reading means the sensor's whole batch is rejected. In a large real fleet with unreliable sensors, partial acceptance plus idempotent ingest would preserve more data. That's noted under "With more time".

**Effect on the rest of the system.** None downstream. Only valid observations are ever stored, evaluated and published, so the alert service is unaffected.

---

## D9. Service boundary: ingest evaluates rules *including* duration; alerts own the lifecycle

**Context.** The brief splits the system into a service that "ingests observations, evaluates rules" and a second that "receives and manages alerts", connected by a broker. The question is where the time-based "condition must persist for `min_duration_s`" logic lives, and therefore what the broker carries.

**Options considered.**

| Option | Ingest does | Alert service does | Strengths | Weaknesses |
|---|---|---|---|---|
| Stateless match in ingest | Band + threshold check only; publishes every match | PENDING → OPEN (duration), dedup, auto-resolve | Ingest stateless and trivially scalable; all time logic in one place (like Prometheus `for:`) | Short bursts still travel over the broker and are discarded downstream |
| **Ingest tracks duration** | Band + threshold check **and** the persistence condition; publishes only once a condition is confirmed, then subsequent matches | Alert lifecycle: open, dedup/update, ack, resolve, auto-resolve | Clean semantic split: ingest decides *whether something is an alert*, the alert service decides *what happens to the alert*; bursts never reach the broker | Ingest is stateful; time logic exists in both services |
| Alert service evaluates rules | Publish every observation | Everything | Simplest ingest | Contradicts the brief |

**Decision.** Ingest tracks duration.

**Why.**
- **Matches the brief's wording literally.** "Evaluating a rule" includes its `min_duration_s` condition, so the ingest service fully decides whether a rule has been *violated*.
- **Clear responsibilities.** The broker carries only *meaningful* events ("this rule is violated by this signal"). Noise such as short bursts is filtered at the source, which reduces broker traffic and alert-service load.
- **The alert service becomes a pure lifecycle manager:** open/dedup, update, acknowledge, resolve, auto-resolve.

**Consequences (designed for explicitly).**
- **Ingest is stateful.** It keeps a *condition state* per (rule, signal): first match time, last match time, contributing observations. Where it's stored is decided in D13, and it determines whether ingest can safely restart or run as several replicas.
- **Message types on the broker.**
  - `condition.confirmed`: the condition has persisted ≥ `min_duration_s`. It carries the rule snapshot (severity, `resolve_after_s`) and the contributing observations collected during the pending phase.
  - `condition.match`: a further match for an already-confirmed condition. The alert service uses it to update `last_seen`, `occurrences`, peak power and sensors.
- **Time logic in two places, with distinct roles.** Ingest decides *when a condition starts* (duration plus max-gap). The alert service decides *when an alert ends* (the auto-resolve sweeper). Both use the same event-time rules (D12).
- **Re-arming.** Once a signal has been silent long enough for its condition to reset, a new match starts a *new* pending period. A new alert after resolution therefore also has to persist for `min_duration_s`, so a short burst after resolution still can't open an alert.

---

## D10. Database layout: one PostgreSQL server, one database per service

**Context.** Two services need persistent storage on a small VM.

**Options considered.**

| Option | Strengths | Weaknesses |
|---|---|---|
| **One server, database per service** | Data ownership enforced (separate DB users); services coupled only through the broker; one container to run | Contributing observations are duplicated in the alert service |
| Shared database | Simplest; direct joins | A schema change in one service can break the other; "distributed monolith" anti-pattern; makes the broker pointless |
| Two Postgres servers | Strongest isolation | Double the RAM and operational cost on a 1 GB VM for no real gain |

**Decision.** One Postgres container with two logical databases:
- `ingest_db`, owned by the `ingest` user: `observations`, `sensors`, `rules`, condition state.
- `alerts_db`, owned by the `alerts` user: `alerts`, `alert_observations`.

**Why.** This is the **database-per-service** principle: each service owns its data and exposes it only through its API or events. Separate credentials make the boundary *enforced*, not merely a convention. We get the isolation without paying for a second database server.

**Consequences.**
- **Contributing observations are denormalized** into `alert_observations` from the event payload. The alert service never queries `ingest_db`. Some data is duplicated, which buys independence between the services.
- **Events carry a rule snapshot** (severity, `resolve_after_s`), so the alert service never needs to read the rules table either. An alert keeps the rule settings it was opened with, even if the rule is edited later.
- **Single point of failure.** One Postgres instance serves both services. That's acceptable here and listed under "Not production-ready".

---

## D11. Data access: SQLAlchemy 2.0 (async) + Alembic

**Context.** Both services need typed database access from async code, and a safe way to evolve the schema across deploys.

**Options considered.**

| Option | Strengths | Weaknesses |
|---|---|---|
| **SQLAlchemy 2.0 async + Alembic** | Python's standard toolkit; ORM with raw-SQL escape hatch; versioned migrations as code | Learning curve; async session details |
| SQLModel | One class for API model and table; less code | Less mature; couples the API shape to the storage shape |
| Raw `asyncpg` | Fast, explicit | Hand-written queries, mapping and migration tooling |

**Decision.** SQLAlchemy 2.0 with the `asyncpg` driver, and Alembic for migrations (one migration history per service).

**Why.**
- **Migrations are schema as code.** Each schema change is a versioned script in the repo. `alembic upgrade head` runs when the container starts, so a deploy brings the database up to the version the code expects, reproducibly, on any environment.
- **Separate API models and table models.** Pydantic models define the API contract; SQLAlchemy models define storage. Either can change without breaking the other.
- **Locking is available when needed.** Dedup needs row locks (`SELECT … FOR UPDATE`), which SQLAlchemy supports directly.

**Trade-off.** Running migrations on container start is simple but means concurrent replicas could race. With more time, migrations would run as a separate one-off job before rollout.

---

## D12. Time semantics: event time, allowed lateness, wall-clock sweeper for silence

**Context.** The brief requires using the observation timestamp (event time), not arrival time, and asks how late and out-of-order observations are handled.

**Key concepts.**
- **Event time:** when the sensor observed the signal (`timestamp`).
- **Processing time:** when our service received it.
- **The core difficulty:** silence produces no events. If an emitter disappears, event time stops advancing for that signal, so a purely event-time clock could never decide that the alert should auto-resolve.

**Options considered.**

| Option | Strengths | Weaknesses |
|---|---|---|
| **Event time + order-independent aggregates + allowed lateness + wall-clock sweeper** | Correct regardless of arrival order; no added latency; simple | Assumes sensor clocks are roughly synced (NTP) |
| Buffer & reorder with watermarks (Flink / Kafka Streams style) | Processes events in true event-time order | Adds N seconds of latency to every alert; much more complex |

**Decision.** Event time everywhere for the data, with a wall-clock timer only for detecting silence.

**Rules.**
1. **Order-independent aggregates.**
   - `first_seen = min(ts)`, `last_seen = max(ts)`
   - `peak_power_dbm = max(power)`
   - `occurrences = count`
   - `sensor_ids = set union`

   Out-of-order delivery (including RabbitMQ redelivery) can't corrupt them.
2. **Duration (ingest, D9).** A condition is confirmed when `max(ts) − min(ts) ≥ min_duration_s` and no gap between consecutive matches exceeds a configurable `max_gap_s`. The gap check stops two short bursts from adding up to one "persistent" signal.
3. **Allowed lateness.** An observation older than `allowed_lateness_s` relative to the newest event time seen for that signal is still **stored**, so the data isn't lost. It doesn't affect condition or alert state; it's logged and counted in a `late_observations_total` metric. Late data never reopens a RESOLVED alert.
4. **Auto-resolve (alert service).** A background sweeper runs every few seconds and resolves alerts where `wall_clock_now − last_seen > resolve_after_s + allowed_lateness_s`. The lateness term gives in-flight late data time to arrive first.
5. **Clock sanity.** Timestamps too far in the future (beyond a configurable skew) are rejected at validation. This protects against a sensor with a broken clock.

**Why.** It satisfies the event-time requirement and handles reordering correctly, without adding buffering latency or stream-processing infrastructure.

**Interview summary.** Event time for the data; wall-clock time only as the timer for detecting silence, because silence produces no events.

---

## D13. Ingest condition state: a PostgreSQL table

**Context.** Because ingest tracks `min_duration_s` (D9), it must remember per (rule, signal): first match time, last match time, and the contributing observations.

**Options considered.**

| Option | Strengths | Weaknesses |
|---|---|---|
| **Postgres table (`rule_conditions` in `ingest_db`)** | Survives restarts and deploys; shared by several ingest replicas; updated atomically with the observation insert | One extra read/write per matching observation |
| In-memory dict | Fastest, simplest | Lost on every deploy or restart (alerts delayed by another `min_duration_s`); ingest limited to a single replica |
| Redis | Fast, shared, built-in expiry (TTL) | A new component to run, secure and explain, for a problem Postgres already solves |

**Decision.** A `rule_conditions` table in `ingest_db`.

**Why.**
- **Deploys happen on every merge.** In-memory state would be wiped each time, and alerts would quietly be delayed.
- **The observation insert and the condition update share one transaction,** so they can never disagree. There's never a stored observation the condition logic didn't account for, or the reverse.
- **Shared state keeps the door open to several ingest replicas.** Concurrent requests for the same condition are not locked today; D31 explains why that is acceptable and how an advisory lock would close the gap.

**Housekeeping.** Conditions whose last match is older than the reset window are deleted by a periodic cleanup, so the table stays small.

---

## D14. Signal identity: rule + sensor + frequency (within tolerance)

**Context.** "The same signal" determines both duration tracking (ingest) and alert deduplication (alert service).

**Options considered.**

| Option | Strengths | Weaknesses |
|---|---|---|
| Rule + frequency tolerance (any sensor) | One emitter heard by several sensors becomes one alert | Mixes evidence from sensors with different clocks and positions into one duration calculation |
| **Rule + sensor + frequency tolerance** | Clear per-sensor attribution; each sensor's timeline is evaluated on its own (no cross-sensor clock-skew effects); simpler logic | One emitter heard by N sensors opens N alerts |
| Rule only | Trivial | Distinct emitters in the same band merge and hide each other |

**Decision.** A signal is identified by **(`rule_id`, `sensor_id`, frequency)**. A match belongs to an existing condition or alert when `|f − f_existing| ≤ freq_tolerance_mhz` (configurable, default 0.1 MHz). We compare against a tolerance instead of rounding to fixed buckets, because buckets split near-identical frequencies at their edges.

**Why.**
- **Separation of concerns between rule types.** "The same emitter seen by several sensors" is exactly what the `multi_sensor` rule type exists to detect. `power_threshold` answers a per-sensor question: *is this sensor seeing a strong, persistent signal?* Mixing sensors inside `power_threshold` would blur the two rule types.
- **Each sensor's evidence is evaluated on its own timeline,** so a sensor with a skewed clock can't make another sensor's burst look "persistent".
- **Simpler, more testable logic.**

**Trade-off (accepted knowingly).** A strong emitter heard by three sensors produces three `power_threshold` alerts, each with `sensor_ids` holding one sensor. The array type is kept for compatibility with the model in the brief and for `multi_sensor` alerts. Grouping related alerts would be an alert-correlation feature for later.

---

## D15. Scope: `power_threshold` only; `multi_sensor` designed but not built

**Context.** `multi_sensor` is optional. The brief prioritizes "a simpler service that is properly deployed through a working pipeline".

**Decision.** Implement `power_threshold` fully. Don't implement `multi_sensor`.

**Simulator scenarios.**
- Background sensors (no alerts)
- Persistent emitter in a protected band (opens an alert)
- Short burst in the same band (no alert)
- Disappearing emitter (auto-resolves)

**How `multi_sensor` would plug in.**
- **Rule shape:** a new `type` with `freq_tolerance_khz`, `min_sensors` and `window_s`.
- **Condition key:** (`rule_id`, frequency), *without* `sensor_id`.
- **Condition state:** tracks distinct `sensor_id`s with their latest timestamp inside a sliding event-time window of `window_s`.
- **Trigger:** `condition.confirmed` is published when the distinct count reaches `min_sensors`.
- **Alert service:** needs no change. It already consumes `condition.confirmed` / `condition.match` generically, and the `sensor_ids` array holds the contributing sensors.

**Why.** The time goes into the deployment, pipeline and rollback, which the brief weights more heavily. The event contract was designed so this rule type adds to ingest without touching the alert service.

---

## D16. Python tooling: uv + ruff + pytest, Python 3.12

**Options considered.**

| Option | Strengths | Weaknesses |
|---|---|---|
| **uv + ruff + pytest** | uv: fast resolver/installer, `pyproject.toml` + `uv.lock` for identical installs in CI, Docker and locally, manages the Python version; ruff: one fast tool for lint and format | Newer tools (uv, ruff), though now widely adopted |
| pip + requirements.txt + flake8 + black + pytest | Classic, universally known | No lock of transitive dependencies without extra tooling; slower; several tools |

**Decision.** uv for dependencies and environments, ruff for linting and formatting, and pytest (with `pytest-asyncio` and `httpx`) for tests, on Python 3.12.

**Why.**
- **Reproducibility.** The lockfile pins every transitive dependency, so the CI test run, the Docker image and a developer laptop use the same versions.
- **One linter.** ruff replaces flake8, isort and black, so CI's lint stage is one command (`ruff check` and `ruff format --check`).
- **Speed.** Fast installs keep the CI pipeline short.

---

## D17. RabbitMQ client: aio-pika

**Options.**
- **aio-pika:** async, with automatic reconnection (`connect_robust`).
- **pika:** synchronous; it would block the event loop.
- **FastStream:** a decorator framework over aio-pika that hides ack and retry semantics.

**Decision.** aio-pika.

**Why.**
- **Native async,** consistent with FastAPI (D1).
- **Self-healing connections.** `connect_robust` reconnects and re-declares topology after a broker restart, e.g. during a deploy.
- **Explicit AMQP primitives.** Exchange, queue, binding, ack and nack appear as-is in the code. The delivery guarantees in D3 are visible and explainable, not hidden behind a framework.

**Topology.**
- One durable **topic exchange**, `rf.events`.
- Routing keys `condition.confirmed` and `condition.match`.
- A durable queue, `alerts.conditions`, bound to `condition.*`.
- A **dead-letter queue** for messages that fail repeatedly.
- Messages are published as persistent; the consumer acks after the database commit.

---

## D18. Metrics: prometheus-fastapi-instrumentator + custom prometheus_client metrics

**Options.**
- **The instrumentator library plus custom metrics.**
- **Hand-written `prometheus_client` middleware.** More code, and easy to make mistakes such as labelling by raw path (unbounded label cardinality: one time series per ID).

**Decision.** The instrumentator provides per-route HTTP request counts and latency histograms. Domain metrics are added with `prometheus_client`:
- **Ingest:** `observations_ingested_total`, `observations_rejected_total`, `late_observations_total`, `conditions_confirmed_total`
- **Alerts:** `alerts_opened_total`, `alerts_resolved_total{reason="auto|manual"}`, `alerts_open` (gauge), `events_consumed_total`

**Key concepts.**
- **Counter:** only increases; query its rate.
- **Gauge:** a current value that goes up and down.
- **Histogram:** bucketed observations, used to compute latency percentiles (p95/p99).
- **Label cardinality:** labels must have a small bounded set of values, which is why we label by route template, never by ID.

---

## D19. Rules configuration: YAML file, seeded if missing; database is the source of truth

**Context.** Rules must be loadable from a file at startup *and* manageable through the API. The service restarts on every deploy, so we have to decide what happens to API edits when the file is loaded again.

**Options.**
- **Seed if missing:** insert file rules whose `rule_id` isn't in the database.
- **File overwrites on startup:** upsert every file rule each time.
- **JSON vs YAML:** the same choices with a different format.

**Decision.** YAML (`rules.yaml`), loaded with `yaml.safe_load`, seeding only missing `rule_id`s.

**Why.**
- **API edits survive deploys.** With "file overwrites", every merge would silently revert operational changes, e.g. re-enable a rule an operator disabled.
- **YAML allows comments,** so each rule can document *why* it exists.
- **`safe_load`, not `load`:** plain `yaml.load` can construct arbitrary Python objects from tagged YAML, a known code-execution risk.

**Trade-off.** After the first startup, editing an existing rule in the file has no effect. Rules are then managed through the API. The README says this explicitly. The file is the *initial* configuration, not ongoing configuration.

---

## D20. Secrets: `.env` written on the VM by the deploy job from GitHub Secrets

**Options.**
- **`.env` from GitHub Secrets.**
- **Docker Compose secrets** (files mounted at `/run/secrets`, read via the `*_FILE` convention).
- **AWS SSM Parameter Store,** fetched with the instance IAM role.

**Decision.** Passwords are stored as GitHub Actions secrets. On each deploy the job writes `.env` on the VM with mode `600`, and Compose injects it as environment variables.

**Why.**
- **Meets the brief:** no secrets in the repo or the image, and all configuration through environment variables.
- **One place to manage secrets,** masked in CI logs.
- **Minimal moving parts.**

**What lives where.**
- **The repo:** a `.env.example` with variable names and dummy values.
- **`.gitignore`:** excludes `.env`.
- **The Docker image:** contains no configuration at all.

**Trade-off.** Secrets are plaintext on the VM's disk and visible via `docker inspect` to anyone with root or Docker access. The production path is SSM Parameter Store or Secrets Manager with an instance role (see "With more time").

---

## D21. Rollback: roll forward with `git revert`

**Context.** The brief asks for "a documented, quick way to return to the previous version", ready to demonstrate.

**Options considered.**

| Option | Speed | Strengths | Weaknesses |
|---|---|---|---|
| Automatic on failed smoke test + manual `workflow_dispatch` redeploy of a previous SHA | Seconds (no rebuild) | Fastest recovery; self-healing on failed deploys | Running version can differ from `main` until fixed; extra workflow logic |
| Manual `workflow_dispatch` only | Seconds | Simple | A broken deploy stays live until someone reacts |
| **`git revert` → normal pipeline** | Minutes (full CI + build) | Git stays the single source of truth; every deployed version is a reviewed, tested commit on `main`; no special deploy path to maintain | Slower; the broken version stays live while the pipeline runs |

**Decision.** Roll forward with `git revert`.

**How to roll back.**
1. `git revert <bad-sha>` and push to `main` (or merge a revert PR).
2. The normal pipeline runs: lint and test → build `:<revert-sha>` → deploy → smoke test.

**Why.**
- **What runs always equals `main`.** There's never a question of which version is live; it's always the head of `main`. That's the GitOps principle.
- **One deploy path.** Rollback uses the same tested pipeline as every release, so the rollback mechanism can't rot unnoticed.
- **Reproducible builds.** Thanks to the lockfile (D16), the rebuilt image matches the earlier good one.

**Trade-off.** Recovery takes as long as a full pipeline run, and while it runs, the broken version stays live. We mitigate this by keeping the pipeline fast (dependency and Docker layer caching). A failed smoke test still fails the pipeline loudly, so a bad deploy is never silent.

**Schema compatibility (applies to any rollback).** Reverting code doesn't revert the database schema. Migrations must follow *expand/contract*: add new columns or tables first, and remove old ones only in a later release, so the previous code version still works against the newer schema.

---

## D22. Container registry: GHCR

**Options.**
- **GHCR:** CI authenticates with the built-in `GITHUB_TOKEN`; free.
- **Docker Hub:** separate account and token; pull rate limits.
- **AWS ECR:** IAM credentials needed in CI and on the VM.

**Decision.** GHCR. Images are tagged `ghcr.io/<owner>/<service>:<commit-sha>`, which is traceable to an exact commit. There is no `latest` tag (D40), and deploys always use the SHA tag.

---

## D23. Repository visibility: public

**Options.**
- **Public:** free unlimited Actions minutes; public GHCR images pull anonymously.
- **Private:** access-controlled; the VM needs a registry token to pull.

**Decision.** Public.

**Why.**
- **The VM can pull images without registry credentials,** so there's one less secret to manage on the server.
- **Reviewers can access everything with no setup.**

Nothing sensitive is in the repository (D20).

---

## D24. Repository layout: monorepo, uv workspace, small shared contract package

**Context.** Two services must agree on the broker message format (`condition.confirmed` / `condition.match`).

**Options.**
- **Shared package:** the contract is defined once.
- **No shared code:** each service keeps its own copy. Fully independent, but the contract can drift silently unless guarded by contract tests.

**Decision.** A single repository structured as a **uv workspace**:

```
services/ingest/     ingest service (FastAPI, rule evaluation, publisher)
services/alerts/     alert service (FastAPI, consumer, lifecycle, sweeper)
shared/rf_common/    event schemas (Pydantic), shared logging/config helpers
simulator/           traffic simulator
infra/terraform/     AWS VM (Terraform + cloud-init)
deploy/              docker compose, nginx config, deploy script
.github/workflows/   CI/CD pipeline
```

**Why.**
- **The message contract is defined once,** as typed Pydantic models. The producer serializes and the consumer validates with the *same* class, so they can't drift apart.
- **One lockfile** for the whole repo (D16).

**Rule for `rf_common`.** It contains *contracts and plumbing only*, never business logic, so the services stay independent in behavior.

**Trade-off.** A change to `rf_common` affects both services and both images. That's acceptable because they're versioned and deployed together from one commit SHA.

---

## D25. Container images: one per service

**Options.**
- **One image per service.**
- **One shared image with two entry points.** Simpler CI, but each service ships the other's code and they can't be versioned or deployed independently.

**Decision.** Two images, `ghcr.io/<owner>/rf-ingest:<sha>` and `ghcr.io/<owner>/rf-alerts:<sha>`, built in parallel CI jobs. Each image contains only its own service plus `rf_common`.

**Why.**
- **Smaller images.**
- **Clear ownership.**
- **Scaling and deploys can be independent,** which is the point of splitting into services.

---

## D26. ASGI server: uvicorn, one process per container

**Options.**
- **uvicorn, single process.**
- **gunicorn managing uvicorn workers.**
- **`uvicorn --workers N`.**

**Decision.** A single uvicorn process per container.

**Why.**
- **One process per container; scale by adding containers.** Docker already provides restarts (`restart: unless-stopped`) and health checks, so a process manager inside the container would duplicate that.
- **Background tasks must not be multiplied.** The alert service runs the RabbitMQ consumer and the auto-resolve sweeper in-process. Multiple workers would each start a consumer, which is harmless (RabbitMQ distributes messages between consumers), and a sweeper, which is wasteful and racy.

**Trade-off.** One CPU core per container. Sufficient for this VM and load; scale out by adding ingest replicas behind Nginx.

---

## D27. Configuration: pydantic-settings

**Options.**
- **pydantic-settings:** typed, validated at startup.
- **`os.getenv`:** no validation; typos surface late as `None`.
- **Dynaconf:** layered config files; overkill.

**Decision.** Each service has a `Settings` class (pydantic-settings) populated from environment variables.

**Why.**
- **Fail fast.** A missing or malformed variable stops the container at startup with a precise error, instead of failing later on first use.
- **`SecretStr` hides passwords** in `repr` and logs.
- **Same validation library as the API models.**

---

## D28. Logging: structured JSON with structlog, to stdout

**Options.**
- **structlog JSON.**
- **stdlib logging + `python-json-logger`:** clunkier context.
- **Plain text:** grep-only.

**Decision.** structlog, emitting one JSON object per line to stdout. It renders human-readable output when running locally in a terminal.

**Why.**
- **Machine-parsable.** Log platforms (Loki, ELK, CloudWatch) can filter by `alert_id`, `rule_id`, `sensor_id` or `level`, e.g. trace one alert across both services.
- **Context binding** attaches identifiers once per request or message, instead of on every call.
- **stdout follows the 12-factor principle.** The app doesn't manage log files. Docker's `json-file` driver collects them with size-based rotation (D6).

---

## D29. Testing: unit tests + integration tests with testcontainers

**Options.**
- **testcontainers:** tests start their own throwaway Postgres and RabbitMQ.
- **GitHub Actions service containers:** simple in CI, but local runs need manual setup.
- **Fakes (SQLite + mocked broker):** fast, but SQLite lacks `SELECT … FOR UPDATE`, so the alert service's row locks (dedup and the auto-resolve sweeper) would be untested.

**Decision.**
- **Unit tests** for pure logic: rule matching, the condition state machine, alert aggregation and lifecycle transitions.
- **Integration tests** for API → Postgres → RabbitMQ → alert service, using **testcontainers**.

**Why.**
- **Laptop and CI parity.** `uv run pytest` behaves the same locally and in CI, with no manual setup.
- **Real dependencies test real behavior,** including transactions, row locks and broker acks.
- **Every run starts from a clean state.**

**Trade-off.** About 10–20 s of container startup per test session, and Docker is required (available on GitHub-hosted Ubuntu runners).

---

## D30. Database + broker consistency: transactional outbox

**Context.** An ingest request writes to **two systems**: Postgres (observations, condition state) and RabbitMQ (events). No transaction spans both, so a crash between the two writes leaves them inconsistent. This is the **dual-write problem**.

**Options considered.**

| Option | Failure behaviour | Strengths | Weaknesses |
|---|---|---|---|
| **Transactional outbox** | Event is published if and only if the data was committed (at-least-once) | Correct; **ingest keeps accepting data while RabbitMQ is down** (events queue in the outbox) | Extra table + relay loop; up to ~1 s added latency (mitigated by waking the relay right after each commit) |
| Publish before commit (with confirms) | Broker down → 503, client retries; commit failure after publish → "phantom" event | Simple; fits all-or-nothing | Ingestion stops when the broker is down; rare phantom events |
| Commit, then publish | Publish failure → **event lost forever**, alert never opens | Simplest | Silent data loss |

**Decision.** Transactional outbox.

**How it works.**
1. Inside the request's transaction, the events are inserted into an `outbox` table **together with** the observations and condition updates. One commit covers all of them.
2. After committing, the request wakes the **relay** (a background task in the ingest service).
3. The relay selects unpublished rows in order (`FOR UPDATE SKIP LOCKED`, so several ingest replicas could relay in parallel without taking the same rows). It publishes each one with **publisher confirms** (RabbitMQ acknowledges it has stored the message) and `mandatory=True` (an unroutable message is an error, not a silent drop). Then it marks the rows as published.
4. If RabbitMQ is unavailable, the relay backs off and retries. Rows stay in the outbox until they're delivered.
5. Published rows are deleted periodically.

**Consequences.**
- Delivery is **at-least-once.** A crash after publishing but before marking a row as sent re-publishes it. The alert service is idempotent (each observation is counted at most once per alert), so a duplicate is harmless.
- `/health` reports the outbox backlog and broker status. Only the database decides the HTTP status: ingest stays **ready** during a broker outage, because it can still do its job.

---

## D31. Concurrent evaluation of the same (rule, sensor): no explicit locking

**Context.** Two requests carrying observations from the same sensor could be processed at the same moment. Each might read "no condition yet" and create one, leaving duplicate pending conditions.

**Options considered.**

| Option | Strengths | Weaknesses |
|---|---|---|
| Postgres advisory transaction lock on hash(rule_id, sensor_id) | Works before any row exists; works across replicas; auto-released at commit or rollback | Serializes work per (rule, sensor); one more concept |
| `SELECT … FOR UPDATE` + retries | Standard row locking | Can't lock a row that doesn't exist yet; the tolerance-based identity rules out a uniqueness constraint, so it stays racy |
| **No explicit locking** | Simplest; no lock waits | Overlapping requests from the same sensor can create duplicate conditions |

**Decision.** No explicit locking.

**Why this is acceptable here.**
- **Requests from one sensor don't normally overlap.** A sensor sends one request at a time, and a batch is processed sequentially inside a single transaction.
- **The impact is contained downstream.** Duplicate conditions can only produce *extra events*, not duplicate alerts. The alert service deduplicates by signal identity (rule + sensor + frequency tolerance) and processes messages **one at a time**, so both events land on the same alert. Its idempotent observation handling stops the extra events from inflating counts.
- **Simplicity.** No lock contention, and nothing extra to reason about.

**Known limitation.** Overlapping requests from the same sensor (client retries, or several ingest replicas) can create a duplicate pending condition. The visible effect is limited to duplicate events. If ingest were scaled out, the fix is a Postgres advisory lock per (rule, sensor), a few lines in the evaluation transaction (see "With more time").

---

## D32. Branching strategy: `main` ← `dev` ← `feature/*` / `fix/*`

**Context.** We need a branching model that defines how changes flow and what the CI/CD pipeline does at each stage.

**Decision.**

```
feature/<name> ─┐
fix/<name>     ─┼─ PR (CI must pass) ──► dev ── PR (CI must pass) ──► main ──► build, publish, deploy, verify
                │
         (cut from dev)
```

| Branch | Purpose | What runs on it |
|---|---|---|
| `feature/*`, `fix/*` | One change each, cut from `dev` | CI (lint + tests) on push and on the PR to `dev` |
| `dev` | Integration branch: completed, reviewed features | CI on push and on the PR to `main` |
| `main` | Released code; always equals what's deployed | CI, then **build & publish image `:<sha>` → deploy → smoke test** |

**Why.**
- **`main` is always deployable and always equals production.** This preserves the guarantee from the rollback decision (D21): a `git revert` on `main` is the rollback.
- **Features are integrated and tested together on `dev`** before a release, so a broken combination of features is caught before it reaches the VM.
- **Small, single-purpose branches** produce a readable history and focused PRs.

**Rules.**
- No direct commits to `main` or `dev`; changes arrive through pull requests.
- A failing CI check blocks the merge (GitHub branch protection: "require status checks to pass").
- Merges keep the full commit history (no squashing), as the brief requires.
- **Hotfixes:** `fix/*` from `dev` → `dev` → `main`. With more time, a hotfix could branch from `main` and be merged back into both.

**Note on history.** The first commits (decision docs and the project skeleton) went directly to `main` before this strategy was adopted. `dev` was then created from that point, and all later work follows the flow above.

---

## D33. AWS region: eu-central-1 (Frankfurt)

**Options.**
- **eu-central-1:** mature, all free-plan instance types, about 50–60 ms from Israel.
- **il-central-1 (Tel Aviv):** lowest latency, but an opt-in region; newer; some instance types may be missing.
- **us-east-1:** the default and cheapest, but about 150 ms away.

**Decision.** eu-central-1.

**Why.** It's a mature region with every instance type we might need, with low latency for interactive SSH and the demo, and no opt-in step that could add risk under time pressure.

---

## D34. Instance size: t3.micro (2 vCPU, 1 GB RAM)

**Options.**
- **t3.micro:** 1 GB, the classic free tier.
- **t3.small:** 2 GB, comfortable.
- **m7i-flex.large:** 8 GB, unnecessary.

**Decision.** t3.micro.

**Why.** It's the cheapest option and stays well inside the free-plan credits. It also forces the stack to be lean, a realistic constraint for edge or sensor-network deployments.

**Memory budget (designed for explicitly).**
- **Swap:** a 2 GB swap file created by cloud-init. It's a safety net against the kernel's out-of-memory killer, not working memory.
- **Postgres:** tuned small (`shared_buffers=64MB`, `max_connections=30`). Each service's pool is 5 connections.
- **RabbitMQ:** `vm_memory_high_watermark` set relative to its container memory limit, so it applies backpressure instead of being killed.
- **Containers:** each has a `mem_limit`, so one runaway process can't take down the whole VM.
- **Services:** one uvicorn process per service (D26).

**Trade-off.** Little headroom. Under heavy simulator load the VM may swap and slow down. If that shows up in testing or the demo, changing `instance_type` to `t3.small` is a one-line Terraform change.

---

## D35. Base image: `python:3.12-slim-bookworm`
glibc wheels exist for asyncpg/uvloop/pydantic-core, so nothing is compiled; a shell remains for debugging. Alpine (musl) risks source builds and subtle runtime differences; distroless ties us to Debian's Python version and removes `docker exec`. *Trade-off:* larger than Alpine (~317 MB on disk uncompressed; layers are shared).

## D36. Multi-stage build with uv, one parametrized Dockerfile
Builder resolves from `uv.lock` (`--frozen --no-dev --package <svc>`), runtime copies only the venv. Dependencies are installed in a separate layer before the code, so code edits don't reinstall deps. Non-root user (UID 10001), `HEALTHCHECK` using Python's urllib (slim has no curl). One `docker/service.Dockerfile` with build args avoids two drifting copies (D25 still holds: two images).

## D37. One Postgres role per service
An init script (first start of an empty volume only) creates `ingest_user`/`alerts_user`, each owning only its database, with `PUBLIC` connect revoked. A bug or compromise in one service cannot read the other's data. Costs two extra secrets.

## D38. A single compose file with `build` + `image`
Local: `docker compose up --build`. VM: CI sets `IMAGE_TAG=<sha>`, then `pull` + `up -d` (never builds on the VM). One source of truth, so local and production cannot drift. Only Nginx publishes a port; every container has a memory limit and rotated JSON logs (10 MB x 3).

## D39. Pipeline shape: CI on PRs/pushes; deploy workflow on `main` reuses CI
`ci.yml` (ruff check + format check + pytest including testcontainers integration tests, on `ubuntu-24.04`) runs on every PR and push to `dev`/`main` and is also callable (`workflow_call`). `deploy.yml` runs on push to `main`: test → build → deploy → smoke test, as dependent jobs, so a failed test never builds or deploys. `concurrency` serializes deploys and never cancels one mid-way.

## D40. Images tagged with the commit SHA only (no `latest`)
Every deploy is traceable to a commit and a rollback targets an exact version. `latest` is mutable and hides what is running. Images are built with `GITHUB_TOKEN` (no stored registry credentials) and layer-cached in the Actions cache.

## D41. Deploy mechanics: tar over SSH, `.env` regenerated each deploy, smoke test from the runner
The runner ships `docker-compose.yml`, `docker/` and `config/` to `/opt/rf`, writes `.env` (mode 600) from GitHub Secrets (D20), logs the VM into GHCR with the run's short-lived token, pulls the two SHA-tagged images and runs `docker compose up -d`. The smoke test then hits the public URL (health of both services, routed API calls, metrics) with retries, so it proves the reverse proxy and the whole path work, not just the containers. The job uses a GitHub `production` environment (optional approval gate).

## D42. VM definition: Terraform (AWS provider) + cloud-init, default VPC, Elastic IP
`infra/terraform` creates a key pair, a security group (22 and 80 only), a t3.micro Ubuntu 24.04 instance (AMI looked up, not hard-coded; encrypted gp3 20 GB; IMDSv2 required) and an Elastic IP. `cloud-init.yaml` installs Docker (Ubuntu's `docker.io` + `docker-compose-v2`), sets Docker and journald log limits, adds 2 GB swap, hardens SSH (keys only, no root) and installs a `rf.service` systemd unit that runs `docker compose up -d` at boot. The user-data changing replaces the VM (immutable). *Trade-offs:* SSH is open to the world because GitHub runners have no fixed IP (key-only); default VPC and local state are not production practice.

## D43. Simulator: real-time, deterministic scenario timeline, pure generation logic
`rf-simulator` posts one batch per second (current UTC timestamps) through the public API, so it exercises Nginx, validation, the broker and the alert lifecycle exactly like real sensors. Scenarios run on a fixed timeline (persistent ISM emitter 5-50 s; 4 s burst at 12 s; GNSS interference 20-40 s; background noise throughout) so one 80 s run shows every lifecycle case. Generation (`scenarios.py`) is pure (no HTTP, no clock), so tests check that every generated observation passes the ingest schema and that noise never crosses a rule threshold. `--seed` makes runs reproducible.

## Not production-ready

- **Single VM, single Postgres, single RabbitMQ:** no high availability; any of them is a single point of failure.
- **Plain HTTP:** no TLS (no domain).
- **SSH open for CI deploys** (key-only).
- **Secrets as a plaintext `.env` on the VM disk.**
- **No database backups or point-in-time recovery.**
- **Local Terraform state.**
- **Rollback takes a full pipeline run** (D21).

## With more time

- Partition observations by time (Postgres native partitioning or TimescaleDB) with a retention policy.
- Kafka, partitioned by `sensor_id`, if ingest volume grows by orders of magnitude.
- Deploy through AWS SSM + GitHub OIDC so port 22 can be closed and no long-lived credential lives in GitHub.
- Partial batch acceptance (`207 Multi-Status`) plus idempotent ingest, for fleets with unreliable sensors.
- HTTPS (a domain plus Let's Encrypt), or TLS terminated at a load balancer.
- Remote Terraform state (S3 plus locking) for team use.
- Implement the `multi_sensor` rule type (design in D15).
- Alert correlation: group per-sensor `power_threshold` alerts for the same emitter.
- Run database migrations as a separate pre-deploy job instead of on container start.
- Secrets from AWS SSM Parameter Store / Secrets Manager via the instance IAM role.
- A fast-path rollback (redeploy a previous SHA image without rebuilding) alongside `git revert`.
- Automated Postgres backups (e.g. `pg_dump` to S3) and a tested restore.
- Advisory lock per (rule, sensor) in ingest evaluation before running several ingest replicas (D31).
