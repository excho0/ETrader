"""Fail-closed guard for long-lived IB position and portfolio caches."""

import math
from decimal import Decimal, InvalidOperation

from app.core.errors import TradingConnectionError
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard


def _finite_number(value: str | float) -> bool:
    try:
        number = Decimal(value) if isinstance(value, str) else value
        return number.is_finite() if isinstance(number, Decimal) else math.isfinite(number)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return False


def _valid_portfolio(proto) -> bool:
    if not (proto.HasField("contract") and proto.HasField("accountName") and proto.accountName
            and proto.HasField("position") and proto.contract.secType):
        return False
    if not _finite_number(proto.position):
        return False
    return all(math.isfinite(getattr(proto, field)) for field in (
        "marketPrice", "marketValue", "averageCost", "unrealizedPNL", "realizedPNL",
    ))


def _valid_position(proto) -> bool:
    if not (proto.HasField("account") and proto.account and proto.HasField("contract")
            and proto.contract.secType and proto.HasField("position")):
        return False
    return _finite_number(proto.position) and math.isfinite(proto.avgCost)


class RiskPositionCacheDecoderGuard:
    """Track malformed callbacks that can leave risk-relevant IB caches stale."""

    _MESSAGE_IDS = (7, 61)  # updatePortfolio, position

    def __init__(self, client, broker, generation: int):
        self.client = client
        self.broker = broker
        self.generation = generation
        self.decoder = broker.client.decoder
        self.protobuf_guard = ProtobufDecoderGuard(
            self.decoder, self._MESSAGE_IDS, validators={7: _valid_portfolio, 61: _valid_position}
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
                "Broker position cache is invalid after a callback or session change; reconnect required"
            )

    def restore(self) -> None:
        """Restore only protobuf callbacks still owned by this guard."""
        self.protobuf_guard.restore()
