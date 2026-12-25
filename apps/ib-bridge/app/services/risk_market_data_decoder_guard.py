"""Fail closed on malformed market-data callbacks for the current IB session."""

import math

from ib_async.util import parseIBDatetime

from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard


class RiskMarketDataDecoderGuard:
    """Validate decoded protobuf observations before they reach shared caches."""

    _MESSAGE_IDS = (1, 2, 17, 21, 86, 87, 99)
    _QUOTE_MESSAGE_IDS = (1, 2, 21, 99)
    _MAX_HISTORICAL_BARS_PER_FRAME = 5_000
    _MAX_HISTORICAL_FRAME_CHARS = 4_194_304
    _MAX_HISTORICAL_NEWS_FRAME_CHARS = 1_048_576
    _MAX_HISTORICAL_NEWS_ROWS = 3_000

    def __init__(self, client, broker, generation: int):
        self.client = client
        self.broker = broker
        self.generation = generation
        self.decoder = broker.client.decoder
        self.wrapper = broker.wrapper
        self.failed = False
        self.failed_message_id: int | None = None
        self.historical_failed = False
        self.news_failed = False
        self.news_requests = {}
        self.original_news = self.wrapper.historicalNews
        self.original_news_end = self.wrapper.historicalNewsEnd
        self.wrapper.historicalNews = self._on_historical_news
        self.wrapper.historicalNewsEnd = self._on_historical_news_end
        validators = {
            1: self._valid_price_tick,
            2: self._valid_size_tick,
            17: self._valid_historical_data,
            21: self._valid_option_tick,
            86: self._valid_historical_news,
            87: self._valid_historical_news_end,
            99: self._valid_tick_by_tick,
        }
        limits = {
            17: self._MAX_HISTORICAL_FRAME_CHARS,
            86: self._MAX_HISTORICAL_NEWS_FRAME_CHARS,
            87: 1024,
        }
        self.proto_guard = ProtobufDecoderGuard(
            self.decoder, self._MESSAGE_IDS, validators=validators,
            max_payload_bytes=limits, on_failure=self._on_decode_failure,
        )

    @staticmethod
    def _valid_req_id(proto) -> bool:
        return proto.HasField("reqId") and 0 <= proto.reqId < 2_147_483_647

    @staticmethod
    def _finite_text(value: str, *, maximum: int = 512, allow_empty: bool = True) -> bool:
        if not isinstance(value, str) or len(value) > maximum or (not allow_empty and not value):
            return False
        if value == "":
            return allow_empty
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            return False

    def _valid_price_tick(self, proto) -> bool:
        return (self._valid_req_id(proto) and proto.HasField("tickType") and proto.HasField("price")
                and math.isfinite(proto.price) and self._finite_text(proto.size))

    def _valid_size_tick(self, proto) -> bool:
        return (self._valid_req_id(proto) and proto.HasField("tickType") and proto.HasField("size")
                and self._finite_text(proto.size))

    def _valid_option_tick(self, proto) -> bool:
        if not self._valid_req_id(proto) or not proto.HasField("tickType"):
            return False
        for descriptor, value in proto.ListFields():
            if descriptor.type in (descriptor.TYPE_DOUBLE, descriptor.TYPE_FLOAT) and not math.isfinite(value):
                return False
        return True

    def _valid_historical_data(self, proto) -> bool:
        if (not self._valid_req_id(proto)
                or len(proto.historicalDataBars) > self._MAX_HISTORICAL_BARS_PER_FRAME):
            return False
        chars = 0
        for bar in proto.historicalDataBars:
            if not bar.HasField("date") or len(bar.date) > 128:
                return False
            chars += len(bar.date)
            if any(not math.isfinite(getattr(bar, name)) for name in ("open", "high", "low", "close")):
                return False
            if (not self._finite_text(bar.volume) or not self._finite_text(bar.WAP)
                    or not bar.HasField("barCount") or bar.barCount < 0):
                return False
            chars += len(bar.volume) + len(bar.WAP)
            if chars > self._MAX_HISTORICAL_FRAME_CHARS:
                return False
        return True

    def _valid_historical_news(self, proto) -> bool:
        valid = (self._valid_req_id(proto)
                 and all(proto.HasField(name) for name in ("time", "providerCode", "articleId", "headline"))
                 and all(isinstance(value, str) for value in
                         (proto.time, proto.providerCode, proto.articleId, proto.headline))
                 and bool(proto.providerCode) and len(proto.time) <= 128
                 and len(proto.providerCode) <= 128 and len(proto.articleId) <= 256
                 and len(proto.headline) <= self._MAX_HISTORICAL_NEWS_FRAME_CHARS
                 and sum(map(len, (proto.time, proto.providerCode, proto.articleId, proto.headline)))
                 <= self._MAX_HISTORICAL_NEWS_FRAME_CHARS)
        if valid:
            try:
                parseIBDatetime(proto.time)
            except Exception:
                valid = False
        if not valid:
            return False
        state = self.news_requests.get(proto.reqId)
        if state is not None:
            if state["failed"] or state["drained"]:
                return False
            if state["rows"] >= state["max_rows"]:
                state["failed"] = True
                return False
            state["rows"] += 1
        return True

    def _valid_historical_news_end(self, proto) -> bool:
        return self._valid_req_id(proto) and proto.HasField("hasMore")

    def _valid_tick_by_tick(self, proto) -> bool:
        if not self._valid_req_id(proto) or not proto.HasField("tickType"):
            return False
        variants = ("historicalTickLast", "historicalTickBidAsk", "historicalTickMidPoint")
        present = [name for name in variants if proto.HasField(name)]
        if len(present) != 1:
            return False
        event = getattr(proto, present[0])
        chars = 0
        for descriptor, value in event.ListFields():
            if descriptor.type in (descriptor.TYPE_DOUBLE, descriptor.TYPE_FLOAT):
                if not math.isfinite(value):
                    return False
            elif descriptor.type == descriptor.TYPE_STRING:
                if not isinstance(value, str) or len(value) > 512:
                    return False
                if descriptor.name in ("size", "sizeBid", "sizeAsk") and not self._finite_text(value):
                    return False
                chars += len(value)
            elif descriptor.type in (descriptor.TYPE_INT32, descriptor.TYPE_INT64,
                                     descriptor.TYPE_UINT32, descriptor.TYPE_UINT64):
                if value < 0:
                    return False
            elif descriptor.message_type is not None:
                for nested_descriptor, nested_value in value.ListFields():
                    if nested_descriptor.type == nested_descriptor.TYPE_STRING:
                        if len(nested_value) > 512:
                            return False
                        if (nested_descriptor.name in ("size", "sizeBid", "sizeAsk")
                                and not self._finite_text(nested_value)):
                            return False
                        chars += len(nested_value)
                    elif nested_descriptor.type in (nested_descriptor.TYPE_DOUBLE, nested_descriptor.TYPE_FLOAT):
                        if not math.isfinite(nested_value):
                            return False
            if chars > 2048:
                return False
        return True

    def _on_decode_failure(self, message_id: int) -> None:
        if message_id == 17:
            self.historical_failed = True
        elif message_id in (86, 87):
            if self.news_requests:
                next(iter(self.news_requests.values()))["failed"] = True
            else:
                self.news_failed = True
        elif message_id in self._QUOTE_MESSAGE_IDS:
            self.failed = True
            if self.failed_message_id is None:
                self.failed_message_id = message_id

    def _on_historical_news(self, req_id, timestamp, provider_code, article_id, headline):
        state = self.news_requests.get(req_id)
        if state is None or not state["failed"]:
            return self.original_news(req_id, timestamp, provider_code, article_id, headline)

    def _on_historical_news_end(self, req_id, has_more):
        result = self.original_news_end(req_id, has_more)
        state = self.news_requests.get(req_id)
        if state is not None:
            state["drained"] = True
            if state["abandoned"]:
                self.news_requests.pop(req_id, None)
        return result

    def begin_news_request(self, req_id: int, max_rows: int) -> None:
        if (self.news_failed or type(req_id) is not int or req_id < 0 or type(max_rows) is not int
                or max_rows < 1 or max_rows > self._MAX_HISTORICAL_NEWS_ROWS or self.news_requests):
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

    def require_news_healthy(self, generation: int, req_id: int) -> None:
        if not self.intact():
            self.news_failed = True
        state = self.news_requests.get(req_id)
        if generation != self.generation or self.news_failed or state is None or state["failed"]:
            raise TradingConnectionError(
                "Broker historical-news observation is invalid after a callback or session change; reconnect required"
            )

    def intact(self) -> bool:
        return (self.client.ib is self.broker and self.broker.client.decoder is self.decoder
                and self.proto_guard.intact()
                and self.wrapper.historicalNews == self._on_historical_news
                and self.wrapper.historicalNewsEnd == self._on_historical_news_end)

    def require_healthy(self, generation: int) -> None:
        if not self.intact():
            self.failed = True
        if generation != self.generation or self.failed:
            raise TradingConnectionError(
                "Broker market-data observation is invalid after a callback or session change; reconnect required"
            )

    def healthy(self) -> bool:
        """Report guard health without changing state or exposing callback data."""
        return not self.failed and self.intact()

    def require_historical_healthy(self, generation: int) -> None:
        if not self.intact():
            self.historical_failed = True
        if generation != self.generation or self.historical_failed:
            raise TradingValidationError(
                "Broker historical-data observation is invalid after a callback or session change; reconnect required"
            )

    def restore(self) -> None:
        if self.wrapper.historicalNews == self._on_historical_news:
            self.wrapper.historicalNews = self.original_news
        if self.wrapper.historicalNewsEnd == self._on_historical_news_end:
            self.wrapper.historicalNewsEnd = self.original_news_end
        self.proto_guard.restore()
