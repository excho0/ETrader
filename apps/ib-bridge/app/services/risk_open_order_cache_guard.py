"""Fail-closed guard for the long-lived IB open-order cache."""

from app.core.errors import TradingConnectionError


class RiskOpenOrderCacheDecoderGuard:
    """Invalidate cached orders after malformed live ``openOrder`` rows."""

    _MESSAGE_IDS = (5,)

    def __init__(self, client, broker, generation: int):
        self.client = client
        self.broker = broker
        self.generation = generation
        self.decoder = broker.client.decoder
        self.handlers = self.decoder.handlers
        self.originals = {message_id: self.handlers.get(message_id) for message_id in self._MESSAGE_IDS}
        if any(not callable(handler) for handler in self.originals.values()):
            raise TradingConnectionError("Broker open-order cache decoder is unavailable")
        self.failed = False
        self.guards = {}
        for message_id, original in self.originals.items():
            def guarded(fields, _original=original):
                try:
                    return _original(fields)
                except Exception:
                    # Decoder.interpret normally logs the raw order frame and
                    # suppresses this error; retain only the failure state.
                    self.failed = True
                    return None

            self.guards[message_id] = guarded
        for message_id, guarded in self.guards.items():
            self.handlers[message_id] = guarded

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
                "Broker open-order cache is invalid after a callback or session change; reconnect required"
            )

    def restore(self) -> None:
        """Restore only callbacks still owned by this guard."""
        for message_id, guard in self.guards.items():
            if self.handlers.get(message_id) is guard:
                self.handlers[message_id] = self.originals[message_id]
