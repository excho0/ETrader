"""Fail-closed guard for persistent IB account and contract P&L caches."""

import threading

from app.core.errors import TradingConnectionError


class RiskPnLCacheDecoderGuard:
    """Invalidate P&L observations after malformed decoder callbacks."""

    _MESSAGE_IDS = (94, 95)  # pnl, pnlSingle (Decoder.wrap handlers)

    def __init__(self, client, broker, generation: int):
        self.client = client
        self.broker = broker
        self.generation = generation
        self.decoder = broker.client.decoder
        self.handlers = self.decoder.handlers
        self.original_logger = self.decoder.logger
        self.original_interpret = self.decoder.interpret
        self.dispatch_local = threading.local()
        self.originals = {message_id: self.handlers.get(message_id) for message_id in self._MESSAGE_IDS}
        if any(not callable(handler) for handler in self.originals.values()):
            raise TradingConnectionError("Broker P&L decoder is unavailable")
        self.failed = False

        guard = self

        class SanitizedDecoderLogger:
            def __getattr__(self, name):
                return getattr(guard.original_logger, name)

            def exception(self, *args, **kwargs):
                if getattr(guard.dispatch_local, "message_id", None) in guard._MESSAGE_IDS:
                    guard.failed = True
                    return None
                return guard.original_logger.exception(*args, **kwargs)

        self.logger_hook = SanitizedDecoderLogger()
        self.logger_hook.original_logger = self.original_logger
        self.decoder.logger = self.logger_hook
        self.interpret_hook = self._guard_interpret
        self.decoder.interpret = self.interpret_hook

    def _guard_interpret(self, fields):
        previous = getattr(self.dispatch_local, "message_id", None)
        try:
            try:
                self.dispatch_local.message_id = int(fields[0])
            except (IndexError, TypeError, ValueError, OverflowError):
                self.dispatch_local.message_id = None
            return self.original_interpret(fields)
        finally:
            self.dispatch_local.message_id = previous

    def intact(self) -> bool:
        return (self.client.ib is self.broker
                and self.broker.client.decoder is self.decoder
                and self.decoder.logger is self.logger_hook
                and self.decoder.interpret is self.interpret_hook
                and all(self.handlers.get(message_id) is original
                        for message_id, original in self.originals.items()))

    def require_healthy(self, generation: int) -> None:
        if not self.intact():
            self.failed = True
        if generation != self.generation or self.failed:
            raise TradingConnectionError(
                "Broker P&L cache is invalid after a callback or session change; reconnect required"
            )

    def restore(self) -> None:
        """Restore only decoder hooks still owned by this guard."""
        if self.decoder.logger is self.logger_hook:
            self.decoder.logger = self.original_logger
        if self.decoder.interpret is self.interpret_hook:
            self.decoder.interpret = self.original_interpret
