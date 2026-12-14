"""Fail-closed guard for the long-lived IB open-order cache."""

import threading

from app.core.errors import TradingConnectionError


def _contains_wrapped_hook(current, expected, attribute: str) -> bool:
    """Return whether a decoder hook is still present beneath a compatible wrapper."""
    visited = set()
    while current is not None and id(current) not in visited:
        if current is expected:
            return True
        visited.add(id(current))
        owner = getattr(current, "__self__", None)
        current = (getattr(owner, attribute, None) if owner is not None
                   else getattr(current, attribute, None))
    return False


class RiskOpenOrderCacheDecoderGuard:
    """Invalidate cached orders after malformed live order callbacks."""

    _MESSAGE_IDS = (5,)
    _LOGGED_MESSAGE_IDS = (3,)  # orderStatus uses Decoder.wrap, which swallows errors.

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

        guard = self

        class SanitizedDecoderLogger:
            def __getattr__(self, name):
                return getattr(guard.original_logger, name)

            def exception(self, *args, **kwargs):
                if getattr(guard.dispatch_local, "message_id", None) in guard._LOGGED_MESSAGE_IDS:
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
                and _contains_wrapped_hook(self.decoder.logger, self.logger_hook, "original_logger")
                and _contains_wrapped_hook(self.decoder.interpret, self.interpret_hook, "original_interpret")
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
        if self.decoder.logger is self.logger_hook:
            self.decoder.logger = self.original_logger
        if self.decoder.interpret is self.interpret_hook:
            self.decoder.interpret = self.original_interpret
