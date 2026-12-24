"""Fail closed on malformed IB open-order protobuf callbacks."""

from decimal import Decimal, InvalidOperation

from app.core.errors import TradingConnectionError
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard


def _decimal_text(value: str) -> bool:
    try:
        return bool(value) and Decimal(value).is_finite()
    except (InvalidOperation, TypeError, ValueError):
        return False


def _valid_open_order(proto) -> bool:
    return (proto.HasField("contract") and proto.HasField("order") and proto.HasField("orderState")
            and proto.contract.secType != "" and proto.order.orderId > 0
            and proto.order.action in {"BUY", "SELL"})


def _valid_order_status(proto) -> bool:
    return (proto.HasField("orderId") and proto.orderId > 0
            and proto.HasField("status") and bool(proto.status)
            and _decimal_text(proto.filled) and _decimal_text(proto.remaining))


class RiskOpenOrderCacheDecoderGuard:
    """Invalidate cached orders after malformed live order callbacks."""

    _MESSAGE_IDS = (5,)
    _LOGGED_MESSAGE_IDS = (3,)  # orderStatus

    def __init__(self, client, broker, generation: int):
        self.client = client
        self.broker = broker
        self.generation = generation
        self.decoder = broker.client.decoder
        self.protobuf_guard = ProtobufDecoderGuard(
            self.decoder, (*self._MESSAGE_IDS, *self._LOGGED_MESSAGE_IDS),
            validators={5: _valid_open_order, 3: _valid_order_status},
        )

    @property
    def failed(self) -> bool:
        return self.protobuf_guard.failed

    def intact(self) -> bool:
        return (self.client.ib is self.broker
                and self.broker.client.decoder is self.decoder
                and self.protobuf_guard.intact())

    def require_healthy(self, generation: int) -> None:
        if not self.intact():
            self.protobuf_guard.failed = True
        if generation != self.generation or self.protobuf_guard.failed:
            raise TradingConnectionError(
                "Broker open-order cache is invalid after a callback or session change; reconnect required"
            )

    def restore(self) -> None:
        """Restore only protobuf hooks still owned by this guard."""
        self.protobuf_guard.restore()
