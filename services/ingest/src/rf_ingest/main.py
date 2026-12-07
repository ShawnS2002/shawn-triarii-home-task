"""Ingest service application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator
from rf_common.db import Database
from rf_common.logging import configure_logging

from rf_ingest.api import clean_validation_errors, router
from rf_ingest.config import Settings, get_settings
from rf_ingest.outbox import OutboxRelay
from rf_ingest.rules import seed_rules

log = structlog.get_logger()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging("ingest", json=settings.log_json, level=settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # --- startup ---
        app.state.settings = settings
        app.state.db = Database(settings.database_url.get_secret_value())
        async with app.state.db.sessions() as session:
            await seed_rules(session, settings.rules_file)  # D19: insert missing rules only
        app.state.relay = OutboxRelay(app.state.db, settings.rabbitmq_url.get_secret_value())
        app.state.relay.start()
        log.info("startup_complete")
        yield
        # --- shutdown (SIGTERM on deploy): stop background work, close connections ---
        await app.state.relay.stop()
        await app.state.db.dispose()
        log.info("shutdown_complete")

    app = FastAPI(
        title="RF Ingest Service",
        version="0.2.0",
        description="Ingests RF observations, evaluates rules, publishes condition events.",
        lifespan=lifespan,
    )
    app.include_router(router)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": "validation_failed",
                "message": "Request rejected; nothing was stored.",
                "detail": clean_validation_errors(exc),
            },
        )

    @app.get("/health", tags=["ops"])
    async def health(response: Response) -> dict:
        """Readiness. HTTP status depends on the database only: with the outbox (D30) ingest
        still does its job while RabbitMQ is down, so a broker outage is reported, not fatal."""
        db_ok = await app.state.db.ping()
        if not db_ok:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {
            "status": "ok" if db_ok else "degraded",
            "checks": {
                "database": db_ok,
                "broker": app.state.relay.broker_connected,
                "outbox_backlog": await app.state.relay.backlog() if db_ok else None,
            },
        }

    Instrumentator().instrument(app).expose(app, include_in_schema=False)
    return app
