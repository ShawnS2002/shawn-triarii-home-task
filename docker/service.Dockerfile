# syntax=docker/dockerfile:1.7
# One Dockerfile, built once per service (D25, D35-D36):
#   docker build -f docker/service.Dockerfile --build-arg PACKAGE=rf-ingest --build-arg SERVICE_DIR=ingest \
#     --build-arg APP=rf_ingest.main:create_app -t rf-ingest .
# Multi-stage: the builder has uv and resolves deps from uv.lock; the runtime gets only the venv.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

# ---------------------------------------------------------------- builder
FROM ${PYTHON_IMAGE} AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
ARG PACKAGE

# 1) Dependencies only (cached until uv.lock or a pyproject changes, not on every code edit).
COPY pyproject.toml uv.lock .python-version ./
COPY shared/rf_common/pyproject.toml shared/rf_common/
COPY services/ingest/pyproject.toml services/ingest/
COPY services/alerts/pyproject.toml services/alerts/
COPY simulator/pyproject.toml simulator/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package "${PACKAGE}" --no-install-workspace

# 2) Our code, installed non-editable so the runtime needs only /app/.venv.
COPY shared shared
COPY services services
COPY simulator simulator
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package "${PACKAGE}" --no-editable

# ---------------------------------------------------------------- runtime
FROM ${PYTHON_IMAGE} AS runtime
ARG SERVICE_DIR
ARG APP
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP=${APP}

# Non-root user with a fixed UID (no login shell, no home dir).
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY services/${SERVICE_DIR}/alembic.ini ./alembic.ini
COPY services/${SERVICE_DIR}/migrations ./migrations
COPY config ./config
COPY --chmod=755 docker/entrypoint.sh /usr/local/bin/entrypoint.sh

USER app
EXPOSE 8000

# python:slim has no curl; urlopen raises on non-2xx (our /health returns 503 when the DB is down).
HEALTHCHECK --interval=15s --timeout=4s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
