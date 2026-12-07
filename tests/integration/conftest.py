"""Integration test environment: real Postgres + RabbitMQ in throwaway containers (D29).

Session-scoped: containers start once (~10-20 s), every test gets clean tables.
Both services run in-process (ASGI), talking to each other through the real broker.
"""

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.rabbitmq import RabbitMqContainer

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def infra():
    with (
        PostgresContainer("postgres:16-alpine", username="rf", password="rf", dbname="rf") as pg,
        RabbitMqContainer("rabbitmq:3.13-alpine", username="rf", password="rf") as mq,
    ):
        host, port = pg.get_container_host_ip(), pg.get_exposed_port(5432)
        admin = create_engine(
            f"postgresql+psycopg2://rf:rf@{host}:{port}/rf", isolation_level="AUTOCOMMIT"
        )
        with admin.connect() as c:
            c.execute(text("CREATE DATABASE ingest_db"))
            c.execute(text("CREATE DATABASE alerts_db"))
        admin.dispose()

        urls = {
            "ingest": f"postgresql+asyncpg://rf:rf@{host}:{port}/ingest_db",
            "alerts": f"postgresql+asyncpg://rf:rf@{host}:{port}/alerts_db",
            "amqp": f"amqp://rf:rf@{mq.get_container_host_ip()}:{mq.get_exposed_port(5672)}/",
        }
        # Apply the real migrations, exactly as the container entrypoint will.
        for svc, var in (("ingest", "INGEST_DATABASE_URL"), ("alerts", "ALERTS_DATABASE_URL")):
            subprocess.run(  # noqa: S603 - fixed command, test-only
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=ROOT / "services" / svc,
                env={**os.environ, var: urls[svc]},
                check=True,
            )
        yield urls


TABLES = {
    "ingest": "observations, sensors, rules, rule_conditions, outbox",
    "alerts": "alert_observations, alerts",
}


@pytest.fixture
def clean_db(infra):
    for svc, tables in TABLES.items():
        url = infra[svc].replace("+asyncpg", "+psycopg2")
        eng = create_engine(url)
        with eng.begin() as c:
            c.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))  # noqa: S608
        eng.dispose()
    return infra


@pytest.fixture
async def clients(clean_db) -> AsyncIterator[tuple[AsyncClient, AsyncClient]]:
    """(ingest, alerts) HTTP clients with both apps fully started (relay, consumer, sweeper)."""
    from rf_alerts.config import Settings as AlertsSettings
    from rf_alerts.main import create_app as alerts_app
    from rf_ingest.config import Settings as IngestSettings
    from rf_ingest.main import create_app as ingest_app

    ingest = ingest_app(
        IngestSettings(
            database_url=clean_db["ingest"],
            rabbitmq_url=clean_db["amqp"],
            rules_file=ROOT / "nonexistent.yaml",  # tests create their own rules
            log_json=False,
            max_gap_s=5,
            allowed_lateness_s=30,
        )
    )
    alerts = alerts_app(
        AlertsSettings(
            database_url=clean_db["alerts"],
            rabbitmq_url=clean_db["amqp"],
            log_json=False,
            sweep_interval_s=0.5,
            allowed_lateness_s=0,  # make auto-resolve fast in tests
        )
    )
    async with LifespanManager(ingest) as im, LifespanManager(alerts) as am:
        async with (
            AsyncClient(transport=ASGITransport(im.app), base_url="http://ingest") as ic,
            AsyncClient(transport=ASGITransport(am.app), base_url="http://alerts") as ac,
        ):
            yield ic, ac
