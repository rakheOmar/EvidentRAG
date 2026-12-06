from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from uuid import uuid4

import aio_pika
import pytest
from aio_pika import DeliveryMode, ExchangeType

from app.infrastructure.db.outbox import DefinitivePublishError
from app.infrastructure.messaging.rabbitmq_publisher import RabbitMQPublisher


@pytest.fixture
def rabbitmq_url() -> str:
    url = os.environ.get("RABBITMQ_TEST_URL")
    if not url:
        pytest.skip("set RABBITMQ_TEST_URL to run RabbitMQ integration tests")
    return url


@pytest.fixture
async def broker_resources(
    rabbitmq_url: str,
) -> AsyncIterator[
    tuple[
        aio_pika.abc.AbstractRobustExchange,
        aio_pika.abc.AbstractRobustQueue,
        aio_pika.abc.AbstractRobustChannel,
    ]
]:
    connection: aio_pika.abc.AbstractConnection | None = None
    for attempt in range(30):
        try:
            connection = await aio_pika.connect_robust(rabbitmq_url)
            break
        except (OSError, aio_pika.exceptions.AMQPConnectionError):
            if attempt == 29:
                raise
            await asyncio.sleep(1)

    assert connection is not None
    channel = await connection.channel()
    exchange_name = f"publisher-itest-{uuid4().hex}"
    exchange = await channel.declare_exchange(
        exchange_name, ExchangeType.TOPIC, durable=True
    )
    queue = await channel.declare_queue(f"publisher-itest-{uuid4().hex}", durable=True)
    try:
        yield exchange, queue, channel
    finally:
        await queue.delete()
        await exchange.delete()
        await connection.close()


@pytest.mark.integration
async def test_publish_confirms_routable_persistent_message(
    rabbitmq_url: str,
    broker_resources: tuple[
        aio_pika.abc.AbstractRobustExchange,
        aio_pika.abc.AbstractRobustQueue,
        aio_pika.abc.AbstractRobustChannel,
    ],
) -> None:
    exchange, queue, _channel = broker_resources
    routing_key = "query.submitted"
    await queue.bind(exchange, routing_key)
    publisher = RabbitMQPublisher(exchange=exchange.name, url=rabbitmq_url)
    await publisher.start()
    try:
        await publisher.publish(
            event_type=routing_key,
            message_id="event-integration-123",
            payload={"message_id": "message-integration-456"},
        )

        message = await queue.get(timeout=5, fail=True)
        assert message.message_id == "event-integration-123"
        assert message.delivery_mode is DeliveryMode.PERSISTENT
        assert message.routing_key == routing_key
        assert message.body == b'{"message_id":"message-integration-456"}'
        await message.ack()
    finally:
        await publisher.close()


@pytest.mark.integration
async def test_publish_raises_for_mandatory_unroutable_message(
    rabbitmq_url: str,
    broker_resources: tuple[
        aio_pika.abc.AbstractRobustExchange,
        aio_pika.abc.AbstractRobustQueue,
        aio_pika.abc.AbstractRobustChannel,
    ],
) -> None:
    exchange, _queue, _channel = broker_resources
    publisher = RabbitMQPublisher(exchange=exchange.name, url=rabbitmq_url)
    await publisher.start()
    try:
        with pytest.raises(DefinitivePublishError, match="NO_ROUTE"):
            await publisher.publish(
                event_type="unbound.routing.key",
                message_id="event-unroutable-123",
                payload={"message_id": "message-unroutable-456"},
            )
    finally:
        await publisher.close()
