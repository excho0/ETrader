import asyncio

import pytest
from ib_async import Contract, IB

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.risk_market_data_decoder_guard import RiskMarketDataDecoderGuard


def make_guard():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    client._session_generation = 1
    guard = RiskMarketDataDecoderGuard(client, broker, generation=1)
    client._risk_market_data_decoder_guard = guard
    return client, broker, guard


@pytest.mark.parametrize("message_id", [1, 2, 21, 99])
def test_malformed_market_data_callbacks_fail_closed_without_logging(message_id, caplog):
    client, broker, guard = make_guard()

    broker.client.decoder.interpret([str(message_id), "PRIVATE_TICK_CANARY"])

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        guard.require_healthy(1)
    assert "PRIVATE_TICK_CANARY" not in caplog.text
    guard.restore()


@pytest.mark.parametrize("frame", [
    ["2", "6", "100", "0", "PRIVATE_SIZE_CANARY"],
    ["2", "6", "100", "0"],
])
def test_malformed_tick_size_is_rejected_without_raw_frame_logging(frame, caplog):
    client, broker, guard = make_guard()

    broker.client.decoder.interpret(frame)

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        guard.require_healthy(1)
    assert "PRIVATE_SIZE_CANARY" not in caplog.text
    guard.restore()


def test_valid_tick_size_callback_is_preserved():
    client, broker, guard = make_guard()
    received = []
    broker.wrapper.tickSize = lambda req_id, tick_type, size: received.append((req_id, tick_type, size))

    broker.client.decoder.interpret(["2", "6", "100", "0", "5.0"])

    guard.require_healthy(1)
    assert received == [(100, 0, 5.0)]
    guard.restore()


@pytest.mark.parametrize("bad_value", ["nan", "inf", "-inf"])
def test_non_finite_tick_size_fails_closed_without_raw_frame_logging(bad_value, caplog):
    client, broker, guard = make_guard()

    broker.client.decoder.interpret(["2", "6", "100", "0", bad_value])

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        guard.require_healthy(1)
    assert bad_value not in caplog.text
    guard.restore()


@pytest.mark.parametrize("bad_field", [4, 5])
@pytest.mark.parametrize("bad_value", ["nan", "inf", "-inf"])
def test_non_finite_price_size_tick_fails_closed_without_raw_frame_logging(
    bad_field, bad_value, caplog
):
    client, broker, guard = make_guard()
    fields = ["1", "6", "100", "1", "10.0", "5.0", "0"]
    fields[bad_field] = bad_value

    broker.client.decoder.interpret(fields)

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        guard.require_healthy(1)
    assert bad_value not in caplog.text
    guard.restore()


def test_malformed_historical_row_rejects_partial_response_without_blocking_quotes(caplog):
    client, broker, guard = make_guard()
    decoder = broker.client.decoder
    valid = ["17", "100", "start", "end", "1", "20261209", "1", "2", "0.5", "1.5", "100", "1.2", "1"]
    malformed = ["17", "100", "start", "end", "1", "20261209", "PRIVATE_HISTORY_CANARY", "2", "0.5", "1.5", "100", "1.2", "1"]

    decoder.interpret(valid)
    decoder.interpret(malformed)
    decoder.interpret(["52", "100", "start", "end"])

    with pytest.raises(TradingValidationError, match="historical-data observation is invalid"):
        guard.require_historical_healthy(1)
    guard.require_healthy(1)
    assert "PRIVATE_HISTORY_CANARY" not in caplog.text
    guard.restore()


@pytest.mark.parametrize("bad_value", ["nan", "inf", "-inf"])
def test_non_finite_historical_values_reject_partial_response_without_blocking_quotes(
    bad_value, caplog
):
    client, broker, guard = make_guard()
    fields = [
        "17", "100", "start", "end", "1", "20261209", "1", "2", "0.5",
        "1.5", "100", "1.2", "1",
    ]
    fields[6] = bad_value

    broker.client.decoder.interpret(fields)
    broker.client.decoder.interpret(["52", "100", "start", "end"])

    with pytest.raises(TradingValidationError, match="historical-data observation is invalid"):
        guard.require_historical_healthy(1)
    guard.require_healthy(1)
    assert bad_value not in caplog.text
    guard.restore()


def test_valid_historical_row_remains_available():
    client, broker, guard = make_guard()
    received = []
    broker.wrapper.historicalData = lambda req_id, bar: received.append((req_id, bar))

    broker.client.decoder.interpret(
        ["17", "100", "start", "end", "1", "20261209", "1", "2", "0.5", "1.5", "100", "1.2", "1"]
    )

    guard.require_historical_healthy(1)
    assert len(received) == 1
    assert received[0][0] == 100
    guard.restore()


def test_oversized_historical_bar_frame_fails_before_retaining_rows():
    client, broker, guard = make_guard()
    received = []
    broker.wrapper.historicalData = lambda req_id, bar: received.append((req_id, bar))

    broker.client.decoder.interpret(["17", "100", "start", "end", "5001"])

    assert received == []
    with pytest.raises(TradingValidationError, match="historical-data observation is invalid"):
        guard.require_historical_healthy(1)
    guard.restore()


def test_historical_news_row_is_collected_and_end_marker_drains_request():
    client, broker, guard = make_guard()
    received = []
    broker.wrapper.historicalNews = lambda *row: received.append(row)
    broker.wrapper.historicalNewsEnd = lambda *end: received.append(end)
    guard.begin_news_request(100, 2)

    broker.client.decoder.interpret(
        ["86", "100", "20261209 12:00:00 UTC", "BZ", "BZ$1", "Headline"]
    )
    broker.client.decoder.interpret(["87", "100", "0"])

    guard.require_news_healthy(1, 100)
    assert received == [
        (100, "20261209 12:00:00 UTC", "BZ", "BZ$1", "Headline"),
        (100, False),
    ]
    guard.finish_news_request(100)
    assert not guard.news_requests
    guard.restore()


def test_malformed_historical_news_after_valid_row_rejects_partial_result_without_logging(caplog):
    client, broker, guard = make_guard()
    received = []
    broker.wrapper.historicalNews = lambda *row: received.append(row)
    broker.wrapper.historicalNewsEnd = lambda *end: received.append(end)
    guard.begin_news_request(100, 2)

    broker.client.decoder.interpret(
        ["86", "100", "20261209 12:00:00 UTC", "BZ", "BZ$1", "Headline"]
    )
    broker.client.decoder.interpret(
        ["86", "100", "invalid timestamp", "BZ", "BZ$2", "PRIVATE_NEWS_CANARY"]
    )
    broker.client.decoder.interpret(["87", "100", "0"])

    with pytest.raises(TradingConnectionError, match="historical-news observation is invalid"):
        guard.require_news_healthy(1, 100)
    assert len(received) == 2
    assert received[0][-1] == "Headline"
    assert received[1] == (100, False)
    assert "PRIVATE_NEWS_CANARY" not in caplog.text
    guard.finish_news_request(100)
    guard.restore()


def test_historical_news_row_limit_rejects_extra_rows_without_retaining_them():
    client, broker, guard = make_guard()
    received = []
    broker.wrapper.historicalNews = lambda *row: received.append(row)
    broker.wrapper.historicalNewsEnd = lambda *end: received.append(end)
    guard.begin_news_request(100, 1)

    for article_id in ("BZ$1", "BZ$2"):
        broker.client.decoder.interpret(
            ["86", "100", "20261209 12:00:00 UTC", "BZ", article_id, "Headline"]
        )
    broker.client.decoder.interpret(["87", "100", "0"])

    with pytest.raises(TradingConnectionError, match="historical-news observation is invalid"):
        guard.require_news_healthy(1, 100)
    assert len(received) == 2
    guard.finish_news_request(100)
    guard.restore()


@pytest.mark.asyncio
async def test_historical_news_client_uses_guarded_request_path():
    client, broker, guard = make_guard()
    client._settings.ib_request_timeout_seconds = 1
    client.ensure_connected = lambda: _connected()
    client.is_connected = lambda: True
    broker.client.getReqId = lambda: 100

    def request_news(req_id, *_args):
        broker.client.decoder.interpret(["85", "1", "BRF", "Provider"])
        broker.client.decoder.interpret(
            ["86", str(req_id), "20261209 12:00:00 UTC", "BZ", "BZ$1", "Headline"]
        )
        broker.client.decoder.interpret(["87", str(req_id), "0"])

    broker.client.reqHistoricalNews = request_news

    result = await client.historical_news(
        con_id=123,
        provider_codes=["BZ"],
        start_date_time="20261209 11:00:00 UTC",
        end_date_time="20261209 12:00:00 UTC",
        total_results=1,
    )

    assert len(result) == 1
    assert result[0].headline == "Headline"
    guard.restore()


@pytest.mark.asyncio
async def test_historical_news_client_rejects_malformed_row_and_end_without_logging(caplog):
    client, broker, guard = make_guard()
    client._settings.ib_request_timeout_seconds = 1
    client.ensure_connected = lambda: _connected()
    client.is_connected = lambda: True
    broker.client.getReqId = lambda: 100

    def request_news(req_id, *_args):
        broker.client.decoder.interpret(
            ["86", str(req_id), "20261209 12:00:00 UTC", "BZ", "BZ$1", "Headline"]
        )
        broker.client.decoder.interpret(
            ["86", str(req_id), "invalid timestamp", "BZ", "BZ$2", "PRIVATE_NEWS_CANARY"]
        )
        broker.client.decoder.interpret(["87", str(req_id), "0"])

    broker.client.reqHistoricalNews = request_news

    with pytest.raises(TradingConnectionError, match="historical-news observation is invalid"):
        await client.historical_news(
            con_id=123,
            provider_codes=["BZ"],
            start_date_time="20261209 11:00:00 UTC",
            end_date_time="20261209 12:00:00 UTC",
            total_results=2,
        )

    assert "PRIVATE_NEWS_CANARY" not in caplog.text
    assert client._historical_news_poisoned_generation == 1
    assert not guard.news_requests
    guard.restore()


@pytest.mark.asyncio
async def test_cancelled_historical_news_request_keeps_guard_until_late_end():
    client, broker, guard = make_guard()
    client._settings.ib_request_timeout_seconds = 1
    client.ensure_connected = lambda: _connected()
    client.is_connected = lambda: True
    broker.client.getReqId = lambda: 100
    request_sent = asyncio.Event()

    def request_news(_req_id, *_args):
        request_sent.set()

    broker.client.reqHistoricalNews = request_news
    task = asyncio.create_task(client.historical_news(
        con_id=123,
        provider_codes=["BZ"],
        start_date_time="20261209 11:00:00 UTC",
        end_date_time="20261209 12:00:00 UTC",
        total_results=1,
    ))
    await request_sent.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert guard.news_requests[100]["abandoned"] is True
    broker.client.decoder.interpret(
        ["86", "100", "20261209 12:00:00 UTC", "BZ", "BZ$1", "Late headline"]
    )
    broker.client.decoder.interpret(["87", "100", "0"])
    assert not guard.news_requests
    assert client._historical_news_poisoned_generation == 1
    guard.restore()


@pytest.mark.asyncio
async def test_historical_news_broker_error_fails_closed():
    client, broker, guard = make_guard()
    client._settings.ib_request_timeout_seconds = 1
    client.ensure_connected = lambda: _connected()
    client.is_connected = lambda: True
    broker.client.getReqId = lambda: 100

    def request_news(req_id, *_args):
        broker.errorEvent.emit(req_id, 162, "Request rejected", None)
        broker.client.decoder.interpret(["87", str(req_id), "0"])

    broker.client.reqHistoricalNews = request_news

    with pytest.raises(TradingConnectionError, match="Broker rejected the historical-news request"):
        await client.historical_news(
            con_id=123,
            provider_codes=["BZ"],
            start_date_time="20261209 11:00:00 UTC",
            end_date_time="20261209 12:00:00 UTC",
            total_results=1,
        )

    assert client._historical_news_poisoned_generation == 1
    assert not guard.news_requests
    guard.restore()


@pytest.mark.asyncio
async def test_historical_news_timeout_keeps_guard_until_late_end():
    client, broker, guard = make_guard()
    client._settings.ib_request_timeout_seconds = 0.01
    client.ensure_connected = lambda: _connected()
    client.is_connected = lambda: True
    broker.client.getReqId = lambda: 100
    broker.client.reqHistoricalNews = lambda *_args: None

    with pytest.raises(TradingConnectionError, match="historical-news request timed out"):
        await client.historical_news(
            con_id=123,
            provider_codes=["BZ"],
            start_date_time="20261209 11:00:00 UTC",
            end_date_time="20261209 12:00:00 UTC",
            total_results=1,
        )

    assert guard.news_requests[100]["abandoned"] is True
    broker.client.decoder.interpret(["87", "100", "0"])
    assert not guard.news_requests
    assert client._historical_news_poisoned_generation == 1
    guard.restore()


async def _connected():
    return None


def test_valid_unrelated_decoder_callback_does_not_poison_market_data():
    client, broker, guard = make_guard()

    broker.client.decoder.interpret(["85", "1", "BRF", "Provider"])

    guard.require_healthy(1)
    guard.restore()


async def test_malformed_tick_blocks_market_data_request_until_reconnect():
    client, broker, guard = make_guard()

    async def connected():
        return None

    client.ensure_connected = connected
    broker.client.decoder.interpret(["1", "PRIVATE_TICK_CANARY"])

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        await client.request_market_data(Contract(conId=123), market_data_type=1)
    assert not broker.wrapper.ticker2ReqId.get("mktData")
    guard.restore()


def test_guard_restores_only_handlers_it_still_owns():
    client, broker, guard = make_guard()

    def replacement(_fields):
        return None

    broker.client.decoder.handlers[1] = replacement

    guard.restore()

    assert broker.client.decoder.handlers[1] is replacement
    assert broker.client.decoder.handlers[21] is guard.originals[21]
    assert broker.client.decoder.handlers[99] is guard.originals[99]
