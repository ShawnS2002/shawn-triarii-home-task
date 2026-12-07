"""RabbitMQ connection + topology, shared by producer and consumer (D3, D17).

Both services declare the *full* topology on connect. Declarations are idempotent (same name and
arguments = no-op), so whichever service starts first creates it, and a message published before
the alert service ever ran still lands in a durable queue instead of being dropped.

    rf.events (topic) --"condition.*"--> alerts.conditions --(rejected)--> rf.events.dlx
                                                                              |
                                                                    alerts.conditions.dlq
"""

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractExchange, AbstractQueue, AbstractRobustConnection

from rf_common.events import ALERTS_DLQ, ALERTS_DLX, ALERTS_QUEUE, EXCHANGE_NAME


async def connect(url: str) -> AbstractRobustConnection:
    # connect_robust: reconnects automatically and re-declares topology after a broker restart.
    return await aio_pika.connect_robust(url, client_properties={"connection_name": "rf"})


async def declare_topology(channel: AbstractChannel) -> tuple[AbstractExchange, AbstractQueue]:
    exchange = await channel.declare_exchange(
        EXCHANGE_NAME, aio_pika.ExchangeType.TOPIC, durable=True
    )
    dlx = await channel.declare_exchange(ALERTS_DLX, aio_pika.ExchangeType.FANOUT, durable=True)
    dlq = await channel.declare_queue(ALERTS_DLQ, durable=True)
    await dlq.bind(dlx)

    queue = await channel.declare_queue(
        ALERTS_QUEUE,
        durable=True,  # the queue definition survives a broker restart
        arguments={"x-dead-letter-exchange": ALERTS_DLX},  # rejected messages go to the DLQ
    )
    await queue.bind(exchange, routing_key="condition.*")
    return exchange, queue
