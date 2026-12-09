"""Fail closed on malformed market-data callbacks for the current IB session."""

from app.core.errors import TradingConnectionError, TradingValidationError


class RiskMarketDataDecoderGuard:
    """Invalidate quote observations if ib_async drops a malformed tick row.

    The decoder catches callback parsing failures and logs the raw frame. A
    malformed tick can therefore disappear while a market-data request still
    has enough other fields to look complete. Quote consumers must reconnect
    before trusting another observation after such a failure.
    """

    _MESSAGE_IDS = (1, 2, 17, 21, 99)  # priceSizeTick, tickSize, historicalData, option computation, tickByTick

    def __init__(self, client, broker, generation: int):
        self.client = client
        self.broker = broker
        self.generation = generation
        self.decoder = broker.client.decoder
        self.handlers = self.decoder.handlers
        self.originals = {message_id: self.handlers.get(message_id) for message_id in self._MESSAGE_IDS}
        if any(not callable(handler) for handler in self.originals.values()):
            raise TradingConnectionError("Broker market-data decoder is unavailable")
        self.failed = False
        self.historical_failed = False
        self.guards = {}
        for message_id, original in self.originals.items():
            def guarded(fields, _original=original, _message_id=message_id):
                if _message_id == 2:
                    return self._tick_size(fields)
                try:
                    return _original(fields)
                except Exception:
                    # Decoder.interpret otherwise logs raw quote fields and
                    # suppresses the exception, which can leave a partial tick.
                    if _message_id == 17:
                        self.historical_failed = True
                    else:
                        self.failed = True
                    return None

            self.guards[message_id] = guarded
        for message_id, guarded in self.guards.items():
            self.handlers[message_id] = guarded

    def _tick_size(self, fields):
        """Decode tickSize explicitly because ib_async.wrap swallows parse errors."""
        try:
            if not isinstance(fields, (list, tuple)) or len(fields) < 5:
                raise ValueError
            req_id = int(fields[2] or 0)
            tick_type = int(fields[3] or 0)
            size = float(fields[4] or 0)
            method = getattr(self.decoder.wrapper, "tickSize", None)
            if method is not None:
                return method(req_id, tick_type, size)
        except Exception:
            # Decoder.wrap catches parse/callback errors and logs the raw frame.
            # Reject this market-data session without retaining or logging it.
            self.failed = True
            return None

    def intact(self) -> bool:
        return (self.client.ib is self.broker
                and self.broker.client.decoder is self.decoder
                and all(self.handlers.get(message_id) is guard
                        for message_id, guard in self.guards.items()))

    def require_healthy(self, generation: int) -> None:
        if not self.intact():
            self.failed = True
        if generation != self.generation or self.failed:
            raise TradingConnectionError(
                "Broker market-data observation is invalid after a callback or session change; reconnect required"
            )

    def require_historical_healthy(self, generation: int) -> None:
        """Reject partial historical responses after a decoder failure."""
        if not self.intact():
            self.historical_failed = True
        if generation != self.generation or self.historical_failed:
            raise TradingValidationError(
                "Broker historical-data observation is invalid after a callback or session change; reconnect required"
            )

    def restore(self) -> None:
        """Restore only callbacks still owned by this guard."""
        for message_id, guard in self.guards.items():
            if self.handlers.get(message_id) is guard:
                self.handlers[message_id] = self.originals[message_id]
