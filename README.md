# RF Alert Manager

Two Python services that turn raw RF (radio-frequency) sensor observations into managed alerts:

- **ingest** validates observations, stores them and evaluates detection rules. When a signal has persisted long enough it publishes a domain event.
- **alerts** consumes those events from RabbitMQ and manages the alert lifecycle: open, deduplicate, acknowledge, auto-resolve, and manual resolve.

The services share no database and talk only through the broker. Everything runs in Docker behind an Nginx reverse proxy on an AWS EC2 VM that is defined in Terraform. GitHub Actions lints, tests, builds, deploys and smoke-tests on every merge to `main`.

| Document | What it covers |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Components, data flow, data model, deployment topology |
| [DECISIONS.md](DECISIONS.md) | 43 design decisions, each with options and trade-offs, plus "not production-ready" and "with more time" |
| [AI_USAGE.md](AI_USAGE.md) | How AI assistance was used and verified |
| [docs/walkthrough/](docs/walkthrough/) | A step-by-step explanation of each part, with Q&A |

**Live deployment:** http://52.29.21.5 (Swagger UI at `/docs`).

---

## Repository layout

```
services/ingest/      ingest service (FastAPI): API, rule evaluation, transactional outbox
services/alerts/      alert service (FastAPI): broker consumer, lifecycle, sweeper, API
shared/rf_common/     shared event contract (Pydantic), logging, DB and broker helpers
simulator/            traffic simulator (rf-simulator CLI)
config/rules.yaml     detection rules, seeded into the DB on first start
tests/integration/    end-to-end tests against real Postgres + RabbitMQ (testcontainers)
docker/               Dockerfile, entrypoint, Nginx/Postgres/RabbitMQ config
docker-compose.yml    the full stack (used locally and on the VM)
infra/terraform/      EC2 VM + security group + Elastic IP + cloud-init
.github/workflows/    ci.yml (lint + tests), deploy.yml (build, push, deploy, smoke test)
scripts/smoke-test.sh post-deploy checks against the public URL
```

## Run locally

Requirements: Docker (with Compose v2). [uv](https://docs.astral.sh/uv/) is only needed for tests and the simulator.

```powershell
Copy-Item .env.example .env        # then replace every "change-me" with a random value
docker compose up -d --build
docker compose ps                  # all five services should become "healthy"
```

The API is at `http://localhost` (or `http://localhost:$HTTP_PORT` if you change the port in `.env`).

Generate traffic and watch alerts appear:

```powershell
uv sync
uv run rf-simulator --url http://localhost --duration 80
curl http://localhost/api/v1/alerts
```

Stop with `docker compose down`; add `-v` to also delete the data volumes.

## API (through Nginx)

| Method | Path | Service | Purpose |
|---|---|---|---|
| POST | `/api/v1/observations` | ingest | One observation or a batch (1-1000). All-or-nothing validation: 201, or 422 with field errors and nothing stored |
| GET | `/api/v1/observations` | ingest | Filter by `sensor_id`, `start`/`end` (event time), `freq_min_mhz`/`freq_max_mhz`; `limit` (max 1000), `offset` |
| GET | `/api/v1/sensors` | ingest | Known sensors, their last location and first/last seen |
| GET/POST | `/api/v1/rules` | ingest | List or create rules |
| PUT/DELETE | `/api/v1/rules/{rule_id}` | ingest | Partial update (e.g. `{"enabled": false}`) or delete |
| GET | `/api/v1/alerts` | alerts | Filter by `state`, `severity`, `sensor_id`, `freq_min_mhz`/`freq_max_mhz`; `limit`, `offset` |
| GET | `/api/v1/alerts/{id}` | alerts | Alert details including contributing observations |
| POST | `/api/v1/alerts/{id}/ack` | alerts | Acknowledge (the alert keeps receiving updates); 409 if resolved |
| POST | `/api/v1/alerts/{id}/resolve` | alerts | Manual resolve |
| GET | `/health`, `/metrics` | ingest | Same paths also available as `/ingest/health`, `/ingest/metrics` |
| GET | `/alerts/health`, `/alerts/metrics` | alerts | Health (503 if the DB is down) and Prometheus metrics |

Example observation:

```json
{"sensor_id": "sensor-tlv-01", "timestamp": "2026-12-07T10:30:00Z", "frequency_mhz": 2437.0,
 "bandwidth_khz": 20000, "power_dbm": -35.0, "location": {"lat": 32.0853, "lon": 34.7818}}
```

## Tests

```powershell
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest            # unit + integration; integration tests need Docker running
```

There are 44 tests:

- Unit tests cover validation, rule evaluation (duration, gaps, late data, frequency tolerance), the event contract and the simulator.
- Integration tests start real Postgres and RabbitMQ containers and drive both services through HTTP. They cover a persistent emitter opening, acknowledging and auto-resolving; a short burst not alerting; noise not alerting; a manual resolve followed by a new alert; a disabled rule; and redelivered or overlapping events not double counting.

## Configuration

All configuration is environment variables. There are no secrets in the repository or the images.

| Variable | Used by | Meaning |
|---|---|---|
| `POSTGRES_PASSWORD` | postgres | superuser password |
| `INGEST_DB_PASSWORD`, `ALERTS_DB_PASSWORD` | postgres, services | per-service DB role passwords (each service can only reach its own DB) |
| `RABBITMQ_USER`, `RABBITMQ_PASSWORD` | rabbitmq, services | broker credentials |
| `IMAGE_REGISTRY`, `IMAGE_TAG` | compose | which images to run (`local` for local builds, the commit SHA on the VM) |
| `HTTP_PORT`, `LOG_LEVEL` | compose | published port and log level |

Service tuning uses the `INGEST_` and `ALERTS_` prefixes, for example `INGEST_MAX_GAP_S`, `INGEST_ALLOWED_LATENESS_S`, `ALERTS_SWEEP_INTERVAL_S` and `ALERTS_FREQ_TOLERANCE_MHZ`. See each service's `config.py`. Rules come from `config/rules.yaml`. They are seeded into the database only if missing, so after that the API (`/api/v1/rules`) is the source of truth.

## Infrastructure (one-time)

```powershell
cd infra/terraform
Copy-Item terraform.tfvars.example terraform.tfvars   # put the deploy public key in it
terraform init
terraform apply
terraform output public_ip
```

This creates a t3.micro Ubuntu 24.04 VM in eu-central-1, a security group open only on 22 and 80, and an Elastic IP. cloud-init installs Docker, caps the container and journal logs, adds swap, hardens SSH and installs a systemd unit that starts the stack on boot. Walkthrough 06 has the details. `terraform destroy` removes everything.

## CI/CD

- **`ci.yml`** runs on every PR and on every push to `dev`/`main`. It runs ruff (lint and format check) and pytest, including the integration tests.
- **`deploy.yml`** runs on every push to `main`. The jobs run in order: test → build and push both images to GHCR, tagged with the commit SHA → deploy over SSH → smoke test.
  - **Deploy step:** copies the compose files, writes `.env` from GitHub Secrets (mode 600), pulls the SHA images and runs `docker compose up -d`.
  - **Smoke test:** calls the public URL and checks both services' health, routed API calls and metrics.

Required repository secrets: `VM_HOST`, `VM_USER`, `SSH_PRIVATE_KEY`, `POSTGRES_PASSWORD`, `INGEST_DB_PASSWORD`, `ALERTS_DB_PASSWORD`, `RABBITMQ_PASSWORD`. The deploy also needs a `production` environment.

Branching: `feature/*` or `fix/*` → PR into `dev` → PR from `dev` into `main`. Merging into `main` deploys.

## Rollback

The primary path is to roll forward with a revert:

```powershell
git checkout dev; git pull
git checkout -b fix/revert-bad-change
git revert <bad-commit-sha>        # use -m 1 for a merge commit
git push -u origin fix/revert-bad-change
# PR into dev, then PR dev -> main: the pipeline tests, builds, deploys and smoke-tests the revert
```

This keeps `main` equal to what is running and records the rollback in history.

There are two faster emergency paths, because every image is kept in GHCR under its SHA tag:

- **From GitHub:** in Actions → Deploy, re-run the workflow of the last good commit.
- **On the VM:**

  ```powershell
  ssh ubuntu@<vm-ip>
  cd /opt/rf
  sed -i 's/^IMAGE_TAG=.*/IMAGE_TAG=<good-sha>/' .env
  docker compose up -d
  ```

Database migrations only move forward, so migrations must stay backward compatible (expand, then contract) for an image rollback to be safe.

## Observability

- **Logs:** structured JSON on stdout (`docker compose logs -f ingest alerts`), with sizes capped by Docker.
- **Metrics:** Prometheus format at `/ingest/metrics` and `/alerts/metrics`:
  - HTTP latency and count
  - observations accepted and rejected
  - events published
  - outbox backlog
  - events consumed, by outcome
  - alerts opened, resolved and active
- **Health:** `/health` on each service reports the database, the broker connection and, for ingest, the outbox backlog. It returns 503 only when the database is unreachable.

## Known limitations

See "Not production-ready" in [DECISIONS.md](DECISIONS.md). In short:

- single VM with no high availability
- plain HTTP
- SSH open for CI
- `.env` in plaintext on the VM
- no database backups
- local Terraform state
