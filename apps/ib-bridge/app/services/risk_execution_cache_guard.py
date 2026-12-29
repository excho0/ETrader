"""Fail closed on malformed persistent IB execution and fill callbacks."""

import math

from app.core.errors import TradingConnectionError
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard


class RiskExecutionCacheDecoderGuard:
    """Invalidate execution observations after malformed protobuf rows."""

    _MESSAGE_IDS = (11, 59)  # execDetails, commissionReport

    @staticmethod
    def _valid_execution(proto) -> bool:
        # Fills of live orders arrive with reqId -1 or without one (ib_async
        # reads a missing reqId as -1); only reqExecutions replies carry a
        # request ID, and ib_async may hand out request ID 0.
        if proto.HasField("reqId") and not -1 <= proto.reqId < 2_147_483_647:
            return False
        if not (proto.HasField("contract") and proto.HasField("execution")):
            return False
        execution = proto.execution
        if not isinstance(execution.execId, str) or not execution.execId or len(execution.execId) > 256:
            return False
        return all(math.isfinite(getattr(execution, name))
                   for name in ("price", "avgPrice", "evMultiplier"))

    @staticmethod
    def _valid_commission(proto) -> bool:
        if (not isinstance(proto.execId, str) or not proto.execId or len(proto.execId) > 256
                or not isinstance(proto.currency, str) or not proto.currency or len(proto.currency) > 12
                or not proto.HasField("commissionAndFees")):
            return False
        return all(math.isfinite(getattr(proto, name))
                   for name in ("commissionAndFees", "realizedPNL", "bondYield"))

    def __init__(self, client, broker, generation: int):
        self.client = client
        self.broker = broker
        self.generation = generation
        self.decoder = broker.client.decoder
        self.protobuf_guard = ProtobufDecoderGuard(
            self.decoder, self._MESSAGE_IDS,
            validators={11: self._valid_execution, 59: self._valid_commission},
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
                "Broker execution cache is invalid after a callback or session change; reconnect required"
            )

    def restore(self) -> None:
        """Restore only protobuf callbacks still owned by this guard."""
        self.protobuf_guard.restore()
