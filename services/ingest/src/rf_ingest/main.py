"""Ingest service application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Response, status
from prometheus_fastapi_instrumentator import Instrumentator
from rf_common.db import Database
from rf_common.logging import configure_logging

from rf_ingest.config import Settings, get_settings

log = structlog.get_logger()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging("ingest", json=settings.log_json, level=settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Startup: open the DB pool. Shutdown: close it cleanly (graceful stop on deploy).
        app.state.db = Database(settings.database_url.get_secret_value())
        log.info("startup_complete")
        yield
        await app.state.db.dispose()
        log.info("shutdown_complete")

    app = FastAPI(title="RF Ingest Service", version="0.1.0", lifespan=lifespan)

    @app.get("/health", tags=["ops"])
    async def health(response: Response) -> dict:
        """Liveness + readiness: 200 only if the database is reachable."""
        db_ok = await app.state.db.ping()
        if not db_ok:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "ok" if db_ok else "degraded", "checks": {"database": db_ok}}

    # Per-route request counts and latency histograms, exposed at /metrics (D18).
    Instrumentator().instrument(app).expose(app, include_in_schema=False)
    return app
