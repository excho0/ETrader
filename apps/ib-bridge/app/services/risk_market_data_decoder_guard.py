"""Fail closed on malformed market-data callbacks for the current IB session."""

import math

from ib_async.util import parseIBDatetime

from app.core.errors import TradingConnectionError, TradingValidationError


class RiskMarketDataDecoderGuard:
    """Invalidate quote observations if ib_async drops a malformed tick row.

    The decoder catches callback parsing failures and logs the raw frame. A
    malformed tick can therefore disappear while a market-data request still
    has enough other fields to look complete. Quote consumers must reconnect
    before trusting another observation after such a failure.
    """

    _MESSAGE_IDS = (1, 2, 17, 21, 86, 87, 99)  # includes historicalNews and its end marker
    _MAX_HISTORICAL_BARS_PER_FRAME = 5_000
    _MAX_HISTORICAL_FRAME_CHARS = 4_194_304
    _MAX_HISTORICAL_NEWS_FRAME_CHARS = 1_048_576
    _MAX_HISTORICAL_NEWS_ROWS = 3_000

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
        self.news_failed = False
        self.news_requests = {}
        self.guards = {}
        for message_id, original in self.originals.items():
            def guarded(fields, _original=original, _message_id=message_id):
                if _message_id == 2:
                    return self._tick_size(fields)
                if _message_id == 1:
                    return self._price_size_tick(fields, _original)
                if _message_id == 17 and not self._historical_frame_is_bounded(fields):
                    self.historical_failed = True
                    return None
                if _message_id in (86, 87):
                    return self._historical_news(fields, _message_id)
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

    def begin_news_request(self, req_id: int, max_rows: int) -> None:
        if (self.news_failed or req_id <= 0 or max_rows < 1
                or max_rows > self._MAX_HISTORICAL_NEWS_ROWS or self.news_requests):
            raise TradingConnectionError("Broker historical-news observation is unavailable")
        self.news_requests[req_id] = {"max_rows": max_rows, "rows": 0, "failed": False, "drained": False,
                                      "abandoned": False}

    def finish_news_request(self, req_id: int, *, abandoned: bool = False) -> None:
        state = self.news_requests.get(req_id)
        if state is None:
            return
        state["abandoned"] = abandoned
        if not abandoned or state["drained"]:
            self.news_requests.pop(req_id, None)

    def _historical_news(self, fields, message_id: int):
        """Decode messages 86/87 without letting ib_async log malformed frames."""
        request_id = None
        try:
            expected_fields = 6 if message_id == 86 else 3
            if (not isinstance(fields, (list, tuple)) or len(fields) != expected_fields
                    or any(type(value) is not str for value in fields)
                    or sum(map(len, fields)) > self._MAX_HISTORICAL_NEWS_FRAME_CHARS
                    or int(fields[0]) != message_id):
                raise ValueError
            request_id = int(fields[1])
            if not 0 < request_id < 2_147_483_647:
                raise ValueError
            wrapper = self.decoder.wrapper
            if message_id == 86:
                parseIBDatetime(fields[2])
                state = self.news_requests.get(request_id)
                if state is not None:
                    if state["failed"]:
                        return None
                    state["rows"] += 1
                    if state["rows"] > state["max_rows"]:
                        state["failed"] = True
                        return None
                wrapper.historicalNews(request_id, fields[2], fields[3], fields[4], fields[5])
            else:
                has_more = int(fields[2])
                if has_more not in (0, 1):
                    raise ValueError
                wrapper.historicalNewsEnd(request_id, bool(has_more))
                state = self.news_requests.get(request_id)
                if state is not None:
                    state["drained"] = True
                    if state["abandoned"]:
                        self.news_requests.pop(request_id, None)
        except Exception:
            state = self.news_requests.get(request_id)
            if state is not None:
                state["failed"] = True
            elif self.news_requests:
                # An unidentifiable malformed frame may belong to the one
                # active request; fail that observation closed.
                next(iter(self.news_requests.values()))["failed"] = True
            else:
                self.news_failed = True
            return None

    def require_news_healthy(self, generation: int, req_id: int) -> None:
        if not self.intact():
            self.news_failed = True
        state = self.news_requests.get(req_id)
        if generation != self.generation or self.news_failed or state is None or state["failed"]:
            raise TradingConnectionError(
                "Broker historical-news observation is invalid after a callback or session change; reconnect required"
            )

    @classmethod
    def _historical_frame_is_bounded(cls, fields) -> bool:
        """Bound historical bars before ib_async appends them to its result list."""
        try:
            if not isinstance(fields, (list, tuple)) or len(fields) < 5:
                return False
            if any(not isinstance(value, str) for value in fields):
                return False
            req_id = int(fields[1])
            count = int(fields[4])
            if req_id <= 0 or count < 0 or count > cls._MAX_HISTORICAL_BARS_PER_FRAME:
                return False
            expected_fields = 5 + count * 8
            if len(fields) != expected_fields or sum(map(len, fields)) > cls._MAX_HISTORICAL_FRAME_CHARS:
                return False
            for index in range(5, expected_fields, 8):
                for value in fields[index + 1:index + 7]:
                    if not math.isfinite(float(value)):
                        return False
                int(fields[index + 7])
            return True
        except (TypeError, ValueError, OverflowError):
            return False

    def _price_size_tick(self, fields, original):
        """Reject non-finite ticks before they can poison the shared Ticker cache."""
        try:
            if not isinstance(fields, (list, tuple)) or len(fields) != 7:
                raise ValueError
            price = float(fields[4])
            size = float(fields[5] or 0)
            if not math.isfinite(price) or not math.isfinite(size):
                raise ValueError
            return original(fields)
        except Exception:
            # Decoder.interpret normally logs the complete raw frame. Keep only
            # the invalidation bit so malformed quote data never enters logs.
            self.failed = True
            return None

    def _tick_size(self, fields):
        """Decode tickSize explicitly because ib_async.wrap swallows parse errors."""
        try:
            if not isinstance(fields, (list, tuple)) or len(fields) < 5:
                raise ValueError
            req_id = int(fields[2] or 0)
            tick_type = int(fields[3] or 0)
            size = float(fields[4] or 0)
            if not math.isfinite(size):
                raise ValueError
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
