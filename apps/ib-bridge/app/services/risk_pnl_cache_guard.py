"""Fail closed on malformed IB account and contract P&L protobuf callbacks."""

import math

from app.core.errors import TradingConnectionError
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard


def _valid_pnl(proto) -> bool:
    if not proto.HasField("reqId") or not 0 <= proto.reqId < 2_147_483_647:
        return False
    return all(math.isfinite(getattr(proto, field)) for field in ("dailyPnL", "unrealizedPnL", "realizedPnL"))


def _valid_pnl_single(proto) -> bool:
    if not proto.HasField("reqId") or not 0 <= proto.reqId < 2_147_483_647:
        return False
    if proto.HasField("position"):
        try:
            if not math.isfinite(float(proto.position)):
                return False
        except (TypeError, ValueError, OverflowError):
            return False
    return all(math.isfinite(getattr(proto, field))
               for field in ("dailyPnL", "unrealizedPnL", "realizedPnL", "value"))


class RiskPnLCacheDecoderGuard:
    """Invalidate P&L observations after malformed decoder callbacks."""

    _MESSAGE_IDS = (94, 95)  # pnl, pnlSingle

    def __init__(self, client, broker, generation: int):
        self.client = client
        self.broker = broker
        self.generation = generation
        self.decoder = broker.client.decoder
        self.protobuf_guard = ProtobufDecoderGuard(
            self.decoder, self._MESSAGE_IDS, validators={94: _valid_pnl, 95: _valid_pnl_single}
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
                "Broker P&L cache is invalid after a callback or session change; reconnect required"
            )

    def restore(self) -> None:
        """Restore only protobuf hooks still owned by this guard."""
        self.protobuf_guard.restore()
