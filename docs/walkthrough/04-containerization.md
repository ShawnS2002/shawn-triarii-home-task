# Walkthrough 04: Containerization (Docker, Compose, Nginx)

## What was built
| File | Purpose |
|---|---|
| `docker/service.Dockerfile` | One multi-stage Dockerfile, built twice (ingest, alerts) via build args |
| `docker/entrypoint.sh` | `alembic upgrade head`, then `exec uvicorn` (PID 1, graceful SIGTERM) |
| `docker-compose.yml` | postgres, rabbitmq, ingest, alerts, nginx; volumes; limits; health checks |
| `docker/postgres/init-dbs.sh` | Creates two DBs and two roles on first start |
| `docker/nginx/nginx.conf` | Path routing; the only published port |
| `docker/rabbitmq/rabbitmq.conf` | Memory watermark for a 1 GB VM |
| `.env.example` | Variable names only; real `.env` is git-ignored |

## How it fits together
Build stage: uv installs only the service's dependencies from `uv.lock` into `/app/.venv`. The runtime stage copies that venv, so uv and build tools never ship. Layers are ordered so dependencies are cached until the lockfile changes.

Startup order: `depends_on: condition: service_healthy` makes services wait for Postgres and RabbitMQ; Nginx waits for both services. The service's own migrations run in the entrypoint, so a deploy needs no extra step (D11); the cost is that several replicas would race (listed in "With more time").

Security: non-root UID 10001, no secrets in the image (`.dockerignore` excludes `.env`, keys), per-service DB roles, one published port, secrets only via environment.

Reliability: `restart: unless-stopped`, named volumes `pgdata` and `rabbitmq-data` (state survives restarts), memory limits so one container can't starve the 1 GB VM, rotated logs.

## Verified locally
Stack came up healthy; a 14 s signal posted through Nginx produced an OPEN alert; `/ingest/health` and `/alerts/health` route correctly; containers run as UID 10001.

## Interview Q&A
- **Why migrations in the entrypoint?** Simple and atomic with the deploy for one instance; Alembic is idempotent. At scale: a separate pre-deploy job.
- **Why `exec`?** So uvicorn is PID 1 and gets SIGTERM; otherwise the shell swallows it and shutdown takes the 10 s kill timeout.
- **Why a Python healthcheck?** Slim has no curl; installing it adds size and attack surface.
- **Why can't services reach each other's DB?** Separate roles/databases (D37).
- **`depends_on` vs readiness?** `depends_on` only orders startup; the services also reconnect (`connect_robust`, relay backoff), so a later broker restart is survived.
