"""Background work of the alert service: the RabbitMQ consumer and the auto-resolve sweeper.

Consumer delivery semantics (D3, D17):
- Messages are processed ONE AT A TIME, in a single loop. Sequential processing is what makes
  dedup safe without extra locking in this service (D31).
- ack only AFTER the database commit: a crash in between means redelivery (at-least-once),
  and redelivery is harmless because processing is idempotent.
- Failure handling:
    invalid message (bad JSON / schema)  -> reject without requeue -> dead-letter queue
    processing failed, DB unreachable    -> requeue and pause (transient: retry later)
    processing failed, DB is fine        -> reject -> dead-letter queue (poison message:
                                            retrying would fail forever and block the queue)
"""

import asyncio

import structlog
from aio_pika.abc import AbstractIncomingMessage, AbstractRobustConnection
from pydantic import ValidationError
from rf_common.broker import connect, declare_topology
from rf_common.db import Database
from rf_common.events import ConditionEvent

from rf_alerts import lifecycle, metrics
from rf_alerts.config import Settings

log = structlog.get_logger(__name__)


class Worker:
    def __init__(self, db: Database, settings: Settings) -> None:
        self._db = db
        self._settings = settings
        self._conn: AbstractRobustConnection | None = None
        self._tasks: list[asyncio.Task] = []

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._consume_forever(), name="alerts-consumer"),
            asyncio.create_task(self._sweep_forever(), name="alerts-sweeper"),
        ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._conn is not None:
            await self._conn.close()

    @property
    def consumer_connected(self) -> bool:
        return self._conn is not None and not self._conn.is_closed

    # --- consumer --------------------------------------------------------------------------

    async def _consume_forever(self) -> None:
        backoff = 1.0
        while True:
            try:
                self._conn = await connect(self._settings.rabbitmq_url.get_secret_value())
                channel = await self._conn.channel()
                # prefetch: at most N unacked messages buffered for this consumer (backpressure)
                await channel.set_qos(prefetch_count=self._settings.prefetch_count)
                _, queue = await declare_topology(channel)
                log.info("consumer_started", queue=queue.name)
                backoff = 1.0
                async with queue.iterator() as messages:
                    async for message in messages:  # sequential: one message at a time
                        await self._handle(message)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("consumer_error", error=str(e), retry_in_s=backoff)
                if self._conn is not None:
                    await self._conn.close()
                    self._conn = None
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _handle(self, message: AbstractIncomingMessage) -> None:
        event_type = message.routing_key or "unknown"
        try:
            event = ConditionEvent.model_validate_json(message.body)
        except ValidationError as e:
            metrics.EVENTS_CONSUMED.labels(event_type, "invalid").inc()
            log.error("event_invalid", message_id=message.message_id, error=str(e)[:500])
            await message.reject(requeue=False)  # -> dead-letter queue
            return

        structlog.contextvars.bind_contextvars(event_id=str(event.event_id))
        try:
            async with self._db.sessions() as session:
                result = await lifecycle.apply_event(
                    session, event, self._settings.freq_tolerance_mhz
                )
                await session.commit()
            await message.ack()  # only after the commit (at-least-once)
            metrics.EVENTS_CONSUMED.labels(event_type, result.outcome).inc()
            log.debug("event_processed", outcome=result.outcome, alert_id=result.alert_id)
        except Exception as e:
            metrics.EVENTS_CONSUMED.labels(event_type, "failed").inc()
            if await self._db.ping():
                log.error("event_poison", error=str(e))
                await message.reject(requeue=False)  # DB fine -> retrying won't help -> DLQ
            else:
                log.warning("event_retry_db_down", error=str(e))
                await message.nack(requeue=True)  # transient -> try again later
                await asyncio.sleep(2)
        finally:
            structlog.contextvars.unbind_contextvars("event_id")

    # --- sweeper ---------------------------------------------------------------------------

    async def _sweep_forever(self) -> None:
        while True:
            try:
                async with self._db.sessions() as session:
                    await lifecycle.auto_resolve(session, self._settings.allowed_lateness_s)
                    await lifecycle.refresh_active_gauge(session)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("sweep_failed", error=str(e))
            await asyncio.sleep(self._settings.sweep_interval_s)
