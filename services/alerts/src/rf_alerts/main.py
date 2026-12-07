"""Alert service application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Response, status
from prometheus_fastapi_instrumentator import Instrumentator
from rf_common.db import Database
from rf_common.logging import configure_logging

from rf_alerts.api import router
from rf_alerts.config import Settings, get_settings
from rf_alerts.worker import Worker

log = structlog.get_logger()


def create_app(settings: Settings | None = None, *, start_worker: bool = True) -> FastAPI:
    settings = settings or get_settings()
    configure_logging("alerts", json=settings.log_json, level=settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.db = Database(settings.database_url.get_secret_value())
        app.state.worker = Worker(app.state.db, settings)
        if start_worker:
            app.state.worker.start()  # consumer + auto-resolve sweeper
        log.info("startup_complete")
        yield
        await app.state.worker.stop()
        await app.state.db.dispose()
        log.info("shutdown_complete")

    app = FastAPI(
        title="RF Alert Service",
        version="0.1.0",
        description="Consumes condition events and manages the alert lifecycle.",
        lifespan=lifespan,
    )
    app.include_router(router)

    @app.get("/health", tags=["ops"])
    async def health(response: Response) -> dict:
        """Readiness: 503 if the database is unreachable. Broker status is reported: while it's
        down the API still serves alerts, and messages wait safely in the durable queue."""
        db_ok = await app.state.db.ping()
        if not db_ok:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {
            "status": "ok" if db_ok else "degraded",
            "checks": {"database": db_ok, "broker": app.state.worker.consumer_connected},
        }

    Instrumentator().instrument(app).expose(app, include_in_schema=False)
    return app
