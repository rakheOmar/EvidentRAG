from __future__ import annotations

from typing import Any, cast

import pytest
from aiormq.exceptions import PublishError as AiormqPublishError
from pamqp.commands import Basic

from app.infrastructure.db.outbox import DefinitivePublishError
from app.infrastructure.messaging.rabbitmq_publisher import RabbitMQPublisher


class Broker:
    def __init__(self, confirmation: object = Basic.Ack(delivery_tag=1)) -> None:
        self.published: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self.confirmation = confirmation

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def publish(self, message: dict[str, Any], **kwargs: Any) -> object:
        self.published.append((message, kwargs))
        return self.confirmation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "confirmation",
    [None, Basic.Nack(delivery_tag=1), Basic.Reject(delivery_tag=1)],
)
async def test_publish_rejects_missing_or_negative_confirmation(
    confirmation: object,
) -> None:
    publisher = RabbitMQPublisher(
        broker=Broker(confirmation=confirmation), exchange="jobs"
    )

    expected_error = TypeError if confirmation is None else DefinitivePublishError
    with pytest.raises(expected_error):
        await publisher.publish(
            event_type="query.submitted",
            message_id="event-123",
            payload={"message_id": "message-456"},
        )


@pytest.mark.asyncio
async def test_publish_accepts_positive_ack_confirmation() -> None:
    publisher = RabbitMQPublisher(
        broker=Broker(confirmation=Basic.Ack(delivery_tag=1)), exchange="jobs"
    )

    await publisher.publish(
        event_type="query.submitted",
        message_id="event-123",
        payload={"message_id": "message-456"},
    )


@pytest.mark.asyncio
async def test_publish_sends_persistent_mandatory_confirmed_message() -> None:
    broker = Broker()
    publisher = RabbitMQPublisher(broker=broker, exchange="jobs")

    await publisher.publish(
        event_type="query.submitted",
        message_id="event-123",
        payload={"message_id": "message-456"},
    )

    assert broker.published == [
        (
            {"message_id": "message-456"},
            {
                "exchange": "jobs",
                "routing_key": "query.submitted",
                "mandatory": True,
                "persist": True,
                "message_id": "event-123",
            },
        )
    ]


@pytest.mark.asyncio
async def test_publish_propagates_unroutable_error() -> None:
    returned = type(
        "ReturnedMessage",
        (),
        {
            "delivery": Basic.Return(
                reply_code=312,
                reply_text="NO_ROUTE",
                exchange="jobs",
                routing_key="query.submitted",
            )
        },
    )()
    unroutable = AiormqPublishError(cast(Any, returned), Basic.Ack(delivery_tag=1))

    class UnroutableBroker(Broker):
        async def publish(self, message: dict[str, Any], **kwargs: Any) -> object:
            raise unroutable

    publisher = RabbitMQPublisher(broker=UnroutableBroker(), exchange="jobs")

    with pytest.raises(DefinitivePublishError, match="NO_ROUTE"):
        await publisher.publish(
            event_type="query.submitted",
            message_id="event-123",
            payload={"message_id": "message-456"},
        )
