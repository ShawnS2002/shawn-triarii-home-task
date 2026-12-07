# Walkthrough 01: The Project Skeleton

This document explains every file in the skeleton commit: **what** it is, **why** it exists, and the **concepts** behind it. Each section ends with likely interview questions and short answers.

---

## 1. The big picture

```
TriaariHomeProject/
├── pyproject.toml            ← workspace root: members, dev tools, lint + test config
├── uv.lock                   ← exact versions of every package (incl. transitive deps)
├── .python-version           ← "3.12": which interpreter uv uses
├── .gitignore / .gitattributes
├── shared/rf_common/         ← shared package: contracts + plumbing (no business logic)
│   ├── pyproject.toml
│   ├── src/rf_common/
│   │   ├── events.py         ← broker message contract
│   │   ├── logging.py        ← structured JSON logging setup
│   │   └── db.py             ← async database engine helper
│   └── tests/test_events.py
├── services/ingest/          ← ingest service (package rf_ingest)
│   ├── pyproject.toml
│   └── src/rf_ingest/{config.py, main.py}
├── services/alerts/          ← alert service (package rf_alerts)
│   ├── pyproject.toml
│   └── src/rf_alerts/{config.py, main.py}
└── simulator/                ← traffic simulator (stub for now)
```

There are **four Python packages in one repository**, managed together as a **uv workspace**.

---

## 2. The workspace: `pyproject.toml` and `uv.lock`

### What a `pyproject.toml` is

`pyproject.toml` is the standard Python project file (PEP 518 and PEP 621). It declares:
- **`[project]`:** the package's name, version, Python version and **dependencies**.
- **`[build-system]`:** which tool turns the source into an installable package (a "build backend").
- **`[tool.*]`:** configuration for tools such as uv, ruff and pytest, all in one file.

### What a workspace is

A **workspace** is several packages in one repo that are resolved and installed **together**:

```toml
[tool.uv.workspace]
members = ["shared/rf_common", "services/ingest", "services/alerts", "simulator"]
```

- **One lockfile.** `uv.lock` records the exact version (and hash) of every package, *including the dependencies of our dependencies* (transitive dependencies). Every machine (your laptop, CI, the Docker build) installs identical versions. That kills "works on my machine".
- **Packages reference each other locally.** `rf-common = { workspace = true }` means "use the copy in this repo", not one from PyPI (the public package index).
- **Virtual root.** `package = false` at the root says the root is only a container for the members. It isn't built or installed itself.

### Dependency groups

```toml
[dependency-groups]
dev = ["pytest", "pytest-asyncio", "httpx", "asgi-lifespan", "ruff", "testcontainers[...]"]
```

Development-only tools are installed locally and in CI, but **not in production images**, which keeps the images smaller and their attack surface lower.

### Build backend: `uv_build`

Each member has:

```toml
[build-system]
requires = ["uv_build>=0.13,<0.14"]
build-backend = "uv_build"
```

The build backend packages the code from `src/<package_name>/`. We use uv's own backend (simple and fast). Alternatives such as hatchling or setuptools would work the same way.

### The `src/` layout

Code lives in `services/ingest/src/rf_ingest/`, not directly in `services/ingest/rf_ingest/`.

**Why:** with a "flat" layout, Python can import the package straight from the folder you're standing in, so tests can pass locally even when the *installed* package is broken (for example a file missing from the build). The `src/` layout forces tests to import the **installed** package, the same thing that ships in the Docker image.

### `.python-version`

Contains `3.12`. uv reads it and uses (and downloads, if needed) Python 3.12 for this project only. The system Python 3.8 is untouched.

**Interview Q&A**
- *Why a lockfile?* Reproducible builds. `pyproject.toml` says "FastAPI ≥ 0.115"; the lockfile says "exactly 0.115.x, with this hash". CI, Docker and laptops are then identical, and a rebuilt image after a `git revert` (D21) has the same dependencies as before.
- *Why a monorepo?* The two services share a message contract and deploy together from one commit SHA. One repo keeps them in sync (D24).

---

## 3. Tool configuration (also in `pyproject.toml`)

### Ruff (lint + format, D16)

```toml
select = ["E", "F", "I", "UP", "B", "ASYNC", "S"]
```

| Code | Ruleset | What it catches |
|---|---|---|
| `E`, `F` | pycodestyle, pyflakes | Style errors, unused imports, undefined names |
| `I` | isort | Import ordering |
| `UP` | pyupgrade | Old syntax that has a modern equivalent |
| `B` | bugbear | Likely bugs, e.g. mutable default arguments |
| `ASYNC` | flake8-async | **Blocking calls inside async functions**, which would freeze the event loop (D1) |
| `S` | bandit | **Security issues**: hard-coded passwords, unsafe YAML loading, `subprocess` with `shell=True`, … |

- `B008` is ignored because FastAPI's `Depends(...)` in default arguments is intentional.
- `S101` (use of `assert`) is ignored in tests, where asserts are the point.
- **CI runs `ruff check` (lint) and `ruff format --check` (formatting).** Either failing blocks the merge.

### Pytest (D29)

```toml
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "session"
asyncio_default_test_loop_scope = "session"
markers = ["integration: needs Docker (testcontainers)"]
```

- **`asyncio_mode = "auto"`:** `async def test_…` functions run automatically on an event loop, without decorating each one.
- **Session loop scope:** all tests share one event loop. This matters later: expensive resources such as the Postgres and RabbitMQ containers and the database engine are created once per test session, and async resources must stay on the loop that created them.
- **The `integration` marker:** lets us run only the fast unit tests (`pytest -m "not integration"`) or everything.

---

## 4. `rf_common/events.py`: the broker contract

This is the **most important file in the skeleton.** It defines exactly what the ingest service sends and the alert service receives.

### Topology constants

```python
EXCHANGE_NAME = "rf.events"           # topic exchange
ALERTS_QUEUE  = "alerts.conditions"   # alert service's queue
ALERTS_DLX / ALERTS_DLQ               # dead-letter exchange + queue
```

**RabbitMQ refresher (D3, D17):**
- **The flow:** the producer publishes to an **exchange** with a **routing key** (e.g. `condition.confirmed`). The exchange copies the message into every **queue** whose **binding** matches the key. We bind `alerts.conditions` with the pattern `condition.*`, so it receives both event types.
- **Dead-lettering:** a message the consumer rejects repeatedly is "dead-lettered" to the DLX and lands in the DLQ for inspection, instead of blocking the queue forever.

**Why constants in the shared package:** both services must agree on the names. Typing them twice invites a typo that silently routes messages nowhere.

### The models (Pydantic)

A **Pydantic model** is a class whose type hints become runtime validation:

```python
class ConditionEvent(BaseModel):
    schema_version: Literal[1] = SCHEMA_VERSION
    event_id: UUID = Field(default_factory=uuid4)
    event_type: EventType
    produced_at: datetime
    rule: RuleSnapshot
    sensor_id: str
    frequency_mhz: float
    observations: list[ObservationRef] = Field(min_length=1)
```

| Field | Purpose |
|---|---|
| `schema_version` | **Contract versioning.** If the format ever changes, the version tells the consumer which shape it's reading. `Literal[1]` means any other value fails validation loudly instead of being misread. |
| `event_id` | A unique ID per message, for tracing a message through logs in both services. `default_factory=uuid4` generates a fresh one per instance. A plain default would share one value across all instances. |
| `event_type` | `condition.confirmed` (rule violated: open or update an alert) or `condition.match` (further match: update the alert). It's a `StrEnum`, so it serializes as a plain string but only allows known values. |
| `produced_at` | Processing time at the producer. Used **only** for debugging and latency; all alert logic uses observation timestamps (event time, D12). |
| `rule: RuleSnapshot` | The rule's settings **at the time of the event** (severity, `resolve_after_s`). The alert service never reads ingest's database (D10). An alert keeps the settings it was opened with even if the rule is edited later. |
| `sensor_id`, `frequency_mhz` | The **signal identity** (D14): rule + sensor + frequency (within tolerance). |
| `observations` | The contributing observations, **copied** into the message (denormalization, D10). `min_length=1`: an event without evidence is invalid. |

**`ObservationRef.observation_id`** is the observation's primary key in `ingest_db`. The alert service stores each `(alert, observation_id)` at most once, so a **redelivered message can't double-count** occurrences. That's the idempotency required by at-least-once delivery (D3).

**`Severity`** is an enum (`LOW`, `MEDIUM`, `HIGH`, `CRITICAL`). The brief only shows `HIGH`; an enum makes typos like `"HIHG"` impossible.

**`DEFAULT_FREQ_TOLERANCE_MHZ = 0.1`:** both services need the same "same signal" tolerance. Each reads it from its own config, and this constant is the shared default so they agree out of the box.

### The tests (`tests/test_events.py`)

1. **Round trip:** an event serialized to JSON (`model_dump_json`) and parsed back (`model_validate_json`) is identical. This is exactly what happens on the wire: the producer serializes, the consumer parses.
2. **An event with no observations is rejected.**
3. **An unknown event type is rejected.**

**Interview Q&A**
- *How do you keep producer and consumer in sync?* A shared, versioned schema. Both sides use the same class, and the version field gives us a way to evolve it.
- *Why copy observations into the message instead of sending only IDs?* The consumer would otherwise have to query the producer's database, which couples the services (the distributed-monolith anti-pattern). Self-contained events keep the services independent.

---

## 5. `rf_common/logging.py`: structured logging (D28)

### The problem

Several things write logs: our code (structlog), uvicorn (the web server, standard `logging`), SQLAlchemy and aio-pika. By default each uses its own format. We want **every line to be one JSON object** with the same fields.

### How structlog works: a processor pipeline

A log call like `log.info("alert_opened", alert_id="a1")` builds a dictionary, `{"event": "alert_opened", "alert_id": "a1"}`. Then it passes the dictionary through a **list of processors**, each adding or transforming fields:

| Processor | Adds |
|---|---|
| `merge_contextvars` | Fields bound earlier for this request or message (e.g. `service`, `request_id`) |
| `add_log_level` | `"level": "info"` |
| `add_logger_name` | `"logger": "rf_ingest.api"` |
| `TimeStamper(fmt="iso", utc=True)` | `"timestamp": "2026-12-07T09:48:24Z"`, in UTC so logs from all machines line up |
| `StackInfoRenderer` / `format_exc_info` | Stack traces as text, when an exception is logged |
| `JSONRenderer` or `ConsoleRenderer` | The final output: JSON in containers, colored text locally (`LOG_JSON=false`) |

### Bridging to standard `logging`

`ProcessorFormatter` is attached to Python's root logging handler. Logs from uvicorn and other libraries (which use standard `logging`) go through the **same processors** (`foreign_pre_chain`), so they come out as JSON too. We also remove uvicorn's own handlers, so its lines aren't printed twice in two formats.

### Context variables

`bind_contextvars(service="ingest")` stores a field in a **context variable**. Python's `contextvars` are values scoped to the current async task: each concurrent request can have its own `request_id` without interfering with others, and every log line in that context includes it automatically.

### Output goes to stdout

Following the **12-factor app** principle, the application doesn't manage log files. It writes to stdout. Docker captures that and rotates it by size (D6).

We verified it works. This is a real line from the smoke test:

```json
{"event": "HTTP Request: GET http://testserver/metrics \"HTTP/1.1 200 OK\"", "service": "ingest", "level": "info", "logger": "httpx", "timestamp": "2026-12-07T09:48:24.645534Z"}
```

That line came from **httpx** (a library using standard logging), yet it's JSON and carries our `service` field. The bridge works.

---

## 6. `rf_common/db.py`: the database helper (D11)

```python
self.engine = create_async_engine(url, pool_pre_ping=True, pool_size=5)
self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
```

| Concept | Explanation |
|---|---|
| **Engine** | SQLAlchemy's entry point to a database. It owns a **connection pool**. |
| **Connection pool** | Opening a Postgres connection is expensive (TCP + authentication + a backend process). The pool keeps up to `pool_size=5` connections open and lends them to requests. |
| **`pool_pre_ping=True`** | Before lending a pooled connection, run a tiny check query. If Postgres restarted (e.g. during a deploy), the dead connection is replaced silently instead of failing the next request. |
| **`asyncpg`** | The async Postgres driver: network waits don't block the event loop. Selected through the URL scheme `postgresql+asyncpg://`. |
| **Session** | A unit of work: you add or change objects inside a session, then `commit()` writes them in one transaction. |
| **`expire_on_commit=False`** | By default SQLAlchemy "expires" objects after a commit, so the next attribute access reloads them from the database. In async code that implicit reload isn't allowed and raises an error. Turning it off keeps the values in memory. |
| **`ping()`** | Runs `SELECT 1`. Used by `/health` to prove the database is actually reachable, not just that the process is alive. |
| **`dispose()`** | Closes all pooled connections on shutdown, so Postgres doesn't keep dead sessions around. |

**Why it's in the shared package:** it's identical plumbing for both services. Each service still has **its own tables in its own database** (D10). This class knows nothing about tables.

---

## 7. `config.py` (per service): configuration (D27)

```python
class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INGEST_", extra="ignore")
    database_url: SecretStr
    rabbitmq_url: SecretStr
    max_gap_s: float = Field(default=5.0, gt=0)
    ...
```

| Concept | Explanation |
|---|---|
| **`BaseSettings`** | Like a Pydantic model, but fields are filled from **environment variables**. |
| **`env_prefix="INGEST_"`** | The field `database_url` reads `INGEST_DATABASE_URL`. The prefix keeps the two services' variables apart in one `.env` file. |
| **Required fields** (no default) | `database_url` and `rabbitmq_url` are required. If one is missing, the service **refuses to start** with a clear error: fail fast. |
| **`SecretStr`** | Prints as `**********`. The password inside the URL can't leak through a log line or an error message. You must call `.get_secret_value()` explicitly to use it. |
| **`Field(gt=0)` / `ge=0`** | Validation on config too: `INGEST_MAX_GAP_S=-5` is rejected at startup. |
| **`extra="ignore"`** | Unrelated environment variables don't cause errors. |
| **`@lru_cache` on `get_settings()`** | Reads the environment once and returns the same object afterwards (a cached singleton). |

**Settings that implement D12 (time semantics):**
- `max_gap_s` (5 s): a gap bigger than this between matches resets a pending condition, so two short bursts can't add up to "persistent".
- `allowed_lateness_s` (30 s): older observations are stored but don't affect condition state.
- `max_future_skew_s` (60 s): timestamps further in the future are rejected (broken sensor clock).
- On the alert service: `sweep_interval_s` (how often the auto-resolve sweeper runs) and `prefetch_count` (RabbitMQ QoS: at most 20 unacknowledged messages held by the consumer at once, which gives backpressure).

---

## 8. `main.py` (per service): the application

### The app factory pattern

```python
def create_app(settings: Settings | None = None) -> FastAPI:
```

Instead of a global `app = FastAPI()` created on import, a **function builds the app**.

**Why:** tests can call `create_app(test_settings)` to get a fresh app pointing at a test database, with no global state leaking between tests. In production, uvicorn calls it: `uvicorn rf_ingest.main:create_app --factory`.

### Lifespan

```python
@asynccontextmanager
async def lifespan(app):
    app.state.db = Database(...)   # startup
    yield                          # the app serves requests here
    await app.state.db.dispose()   # shutdown
```

- **Code before `yield` runs once at startup; code after it runs once at shutdown.**
- **Graceful shutdown:** on deploy, Docker sends SIGTERM. Uvicorn stops accepting new requests, finishes the ones in flight, then runs the shutdown half, which closes database connections cleanly.
- **What will live here later:** the RabbitMQ connection, the consumer and the sweeper all start and stop in this hook.
- **`app.state`** is a place to keep shared objects (the database, the broker connection) attached to the app instead of in global variables.

### `/health`

```python
db_ok = await app.state.db.ping()
if not db_ok: response.status_code = 503
return {"status": "ok" | "degraded", "checks": {"database": db_ok}}
```

- **Liveness vs readiness:** *liveness* asks "is the process alive?"; *readiness* asks "can it do useful work?" This endpoint checks **readiness**: it returns 200 only if the database answers, as the brief requires.
- **Status code 503 (Service Unavailable)** on failure, so machines don't have to parse the body. Docker's `HEALTHCHECK`, the CI smoke test and Nginx can all just look at the status code.
- **The body lists each check,** so a human can see *which* dependency failed.

### `/metrics`

```python
Instrumentator().instrument(app).expose(app, include_in_schema=False)
```

- **`instrument`:** adds middleware that records, for every request, a counter (requests by route, method and status) and a **histogram** of durations.
- **`expose`:** adds `GET /metrics` in the **Prometheus text format**, which Prometheus scrapes periodically. `include_in_schema=False` hides it from the API docs, since it's for machines.
- **Labels by route template** (`/api/v1/alerts/{alert_id}`), never by the raw path, so label cardinality stays bounded (D18).
- **Domain metrics** (`observations_ingested_total`, `alerts_open`, …) are added with the features.

### What the smoke test proved

Both apps were built with dummy settings:
- `GET /metrics` → **200**
- routes include `/health` and `/docs`
- logs come out as JSON

---

## 9. What's intentionally *not* here yet

- Database tables and Alembic migrations
- Observation, rule and alert endpoints
- RabbitMQ publisher and consumer
- Condition logic and the auto-resolve sweeper
- Simulator scenarios
- Integration tests

Each arrives in the next commits, with its own walkthrough.
