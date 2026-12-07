"""Outbox relay (D30): publishes committed events to RabbitMQ, then marks them published.

Runs as a background task inside the ingest service. Woken immediately after each commit (low
latency), and also polls every second as a safety net (e.g. after a broker outage).
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import aio_pika
import structlog
from aio_pika.abc import AbstractExchange, AbstractRobustConnection
from rf_common.broker import connect, declare_topology
from rf_common.db import Database
from sqlalchemy import delete, func, select

from rf_ingest import metrics
from rf_ingest.models import OutboxEvent, RuleCondition

log = structlog.get_logger(__name__)

BATCH = 100
POLL_S = 1.0
MAX_BACKOFF_S = 30.0
KEEP_PUBLISHED = timedelta(hours=1)
STALE_CONDITION = timedelta(hours=1)


class OutboxRelay:
    def __init__(self, db: Database, rabbitmq_url: str) -> None:
        self._db = db
        self._url = rabbitmq_url
        self._wake = asyncio.Event()
        self._conn: AbstractRobustConnection | None = None
        self._exchange: AbstractExchange | None = None
        self._tasks: list[asyncio.Task] = []

    # --- lifecycle -------------------------------------------------------------------------

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._run(), name="outbox-relay"),
            asyncio.create_task(self._housekeeping(), name="ingest-housekeeping"),
        ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._conn is not None:
            await self._conn.close()

    def notify(self) -> None:
        """Called after a commit that wrote outbox rows: publish now instead of at next poll."""
        self._wake.set()

    @property
    def broker_connected(self) -> bool:
        return self._conn is not None and not self._conn.is_closed

    # --- relay loop ------------------------------------------------------------------------

    async def _ensure_exchange(self) -> AbstractExchange:
        if self._exchange is None:
            self._conn = await connect(self._url)
            # publisher_confirms: publish() returns only after RabbitMQ has taken responsibility.
            channel = await self._conn.channel(publisher_confirms=True)
            self._exchange, _ = await declare_topology(channel)
            log.info("broker_connected")
        return self._exchange

    async def _run(self) -> None:
        backoff = 1.0
        while True:
            try:
                published = await self._publish_batch()
                backoff = 1.0
                if published == BATCH:
                    continue  # more waiting: keep draining without sleeping
            except asyncio.CancelledError:
                raise
            except Exception as e:  # broker or DB unavailable: back off and retry, never crash
                metrics.PUBLISH_FAILURES.inc()
                log.warning("outbox_publish_failed", error=str(e), retry_in_s=backoff)
                self._exchange = None
                if self._conn is not None:
                    await self._conn.close()
                    self._conn = None
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_S)  # exponential backoff
                continue
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=POLL_S)
            except TimeoutError:
                pass
            self._wake.clear()

    async def _publish_batch(self) -> int:
        exchange = await self._ensure_exchange()
        async with self._db.sessions() as session:
            # SKIP LOCKED: if several replicas relay concurrently, each takes different rows.
            rows = (
                (
                    await session.execute(
                        select(OutboxEvent)
                        .where(OutboxEvent.published_at.is_(None))
                        .order_by(OutboxEvent.id)
                        .limit(BATCH)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            # If a publish fails midway, the exception rolls back this transaction: rows already
            # sent stay unmarked and are sent again later (at-least-once; consumer is idempotent).
            for row in rows:
                await exchange.publish(
                    aio_pika.Message(
                        body=_json_bytes(row.payload),
                        content_type="application/json",
                        message_id=str(row.event_id),
                        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,  # survives broker restart
                    ),
                    routing_key=row.routing_key,
                    mandatory=True,  # unroutable = error (retried), never a silent drop
                )
                row.published_at = datetime.now(UTC)
                metrics.EVENTS_PUBLISHED.labels(routing_key=row.routing_key).inc()
            await session.commit()
            backlog = await session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.published_at.is_(None))
            )
            metrics.OUTBOX_BACKLOG.set(backlog or 0)
            return len(rows)

    async def _housekeeping(self) -> None:
        """Every minute: drop old published outbox rows and long-idle condition rows."""
        while True:
            await asyncio.sleep(60)
            try:
                now = datetime.now(UTC)
                async with self._db.sessions() as session:
                    await session.execute(
                        delete(OutboxEvent).where(OutboxEvent.published_at < now - KEEP_PUBLISHED)
                    )
                    await session.execute(
                        delete(RuleCondition).where(RuleCondition.last_ts < now - STALE_CONDITION)
                    )
                    await session.commit()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("housekeeping_failed", error=str(e))

    async def backlog(self) -> int | None:
        try:
            async with self._db.sessions() as session:
                return await session.scalar(
                    select(func.count())
                    .select_from(OutboxEvent)
                    .where(OutboxEvent.published_at.is_(None))
                )
        except Exception:
            return None


def _json_bytes(payload: dict) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode()
