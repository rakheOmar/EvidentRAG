from __future__ import annotations

from typing import Any, Protocol

from aiormq.exceptions import PublishError as AiormqPublishError
from faststream.rabbit import Channel, RabbitBroker
from pamqp.commands import Basic

from app.infrastructure.db.outbox import DefinitivePublishError


class _Broker(Protocol):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def publish(
        self,
        message: dict[str, Any],
        *,
        exchange: str,
        routing_key: str,
        mandatory: bool,
        persist: bool,
        message_id: str,
    ) -> object: ...


class RabbitMQPublisher:
    """Publish durable, confirmed events through RabbitMQ."""

    def __init__(
        self,
        *,
        exchange: str,
        url: str = "amqp://guest:guest@localhost:5672/",
        broker: _Broker | None = None,
    ) -> None:
        self._exchange = exchange
        self._broker = (
            broker
            if broker is not None
            else RabbitBroker(
                url,
                default_channel=Channel(
                    publisher_confirms=True,
                    on_return_raises=True,
                ),
            )
        )

    async def start(self) -> None:
        await self._broker.start()

    async def close(self) -> None:
        await self._broker.stop()

    async def publish(
        self,
        *,
        event_type: str,
        message_id: str,
        payload: dict[str, Any],
    ) -> None:
        try:
            confirmation = await self._broker.publish(
                payload,
                exchange=self._exchange,
                routing_key=event_type,
                mandatory=True,
                persist=True,
                message_id=message_id,
            )
        except AiormqPublishError as exc:
            # aiormq raises PublishError for a Basic.Return when mandatory
            # publishing finds no route: the broker definitively rejected it.
            returned = getattr(getattr(exc, "message", None), "delivery", None)
            diagnostic = (
                f"RabbitMQ returned unroutable message: "
                f"{returned.reply_code} {returned.reply_text}"
                if isinstance(returned, Basic.Return)
                else str(exc)
            )
            raise DefinitivePublishError(diagnostic) from exc
        if isinstance(confirmation, (Basic.Nack, Basic.Reject)):
            raise DefinitivePublishError(
                f"RabbitMQ negatively confirmed publish: {confirmation!r}"
            )
        if not isinstance(confirmation, Basic.Ack):
            raise TypeError(
                "RabbitMQ publish did not receive a positive publisher confirmation"
            )
