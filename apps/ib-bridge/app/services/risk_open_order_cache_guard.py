"""Fail closed on malformed IB open-order protobuf callbacks."""

from decimal import Decimal, InvalidOperation

from app.core.errors import TradingConnectionError
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard


def _decimal_text(value: str) -> bool:
    try:
        return bool(value) and Decimal(value).is_finite()
    except (InvalidOperation, TypeError, ValueError):
        return False


_INT32_MIN = -2_147_483_648
_INT32_MAX = 2_147_483_647


def _valid_order_identity(order_id: int, perm_id: int) -> bool:
    """API orders have orderId > 0. Orders placed in TWS, mobile or web have
    orderId 0, or a negative ID when client 0 binds them; ib_async keys those
    by permId, so they need one."""
    if not _INT32_MIN <= order_id <= _INT32_MAX:
        return False
    return order_id > 0 or perm_id > 0


def _valid_open_order(proto) -> bool:
    return (proto.HasField("contract") and proto.HasField("order") and proto.HasField("orderState")
            and proto.contract.secType != ""
            and _valid_order_identity(proto.order.orderId, proto.order.permId)
            and proto.order.action in {"BUY", "SELL"})


def _valid_order_status(proto) -> bool:
    return (proto.HasField("orderId") and _valid_order_identity(proto.orderId, proto.permId)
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
