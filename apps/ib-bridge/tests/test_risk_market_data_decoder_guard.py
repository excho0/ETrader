import asyncio

import pytest
from ib_async import Contract, IB

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.risk_market_data_decoder_guard import RiskMarketDataDecoderGuard


def process_frame(decoder, fields):
    message_id = int(fields[0])
    proto = decoder._protoDispatch[message_id].protoClass()
    if message_id in (1, 2):
        if len(fields) > 2 and fields[2].isdigit():
            proto.reqId = int(fields[2])
        if len(fields) > 3 and fields[3].isdigit():
            proto.tickType = int(fields[3])
        if message_id == 1:
            if len(fields) > 4:
                proto.price = float(fields[4])
            if len(fields) > 5:
                proto.size = fields[5]
            if len(fields) > 6 and fields[6].isdigit():
                proto.attrMask = int(fields[6])
        elif len(fields) > 4:
            proto.size = fields[4]
    elif message_id == 17:
        if len(fields) > 1 and fields[1].isdigit():
            proto.reqId = int(fields[1])
        if len(fields) > 4 and fields[4].isdigit():
            count = int(fields[4])
            for index in range(count):
                start = 5 + index * 8
                if len(fields) < start + 8:
                    break
                bar = proto.historicalDataBars.add()
                bar.date = fields[start]
                for name, offset in (("open", 1), ("high", 2), ("low", 3), ("close", 4)):
                    try:
                        setattr(bar, name, float(fields[start + offset]))
                    except ValueError:
                        setattr(bar, name, float("nan"))
                bar.volume = fields[start + 5]
                bar.WAP = fields[start + 6]
                if fields[start + 7].isdigit():
                    bar.barCount = int(fields[start + 7])
            for _ in range(max(0, count - len(proto.historicalDataBars))):
                proto.historicalDataBars.add()
    elif message_id in (21, 99):
        if len(fields) > 2 and fields[2].isdigit():
            proto.reqId = int(fields[2])
        if len(fields) > 3 and fields[3].isdigit():
            proto.tickType = int(fields[3])
    elif message_id == 86:
        if len(fields) > 1 and fields[1].isdigit():
            proto.reqId = int(fields[1])
        for name, index in (("time", 2), ("providerCode", 3), ("articleId", 4), ("headline", 5)):
            if len(fields) > index:
                setattr(proto, name, fields[index])
    elif message_id == 87:
        if len(fields) > 1 and fields[1].isdigit():
            proto.reqId = int(fields[1])
        if len(fields) > 2 and fields[2] in ("0", "1"):
            proto.hasMore = fields[2] == "1"
    elif message_id == 52:
        if len(fields) > 1 and fields[1].isdigit():
            proto.reqId = int(fields[1])
    elif message_id == 85 and len(fields) > 3:
        provider = proto.newsProviders.add()
        provider.providerCode = fields[2]
        provider.providerName = fields[3]
    decoder.processProtoBuf(message_id, proto.SerializeToString())


def make_guard(*, historical_news=None, historical_news_end=None):
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    client._session_generation = 1
    if historical_news is not None:
        broker.wrapper.historicalNews = historical_news
    if historical_news_end is not None:
        broker.wrapper.historicalNewsEnd = historical_news_end
    guard = RiskMarketDataDecoderGuard(client, broker, generation=1)
    client._risk_market_data_decoder_guard = guard
    return client, broker, guard


@pytest.mark.parametrize("message_id", [1, 2, 21, 99])
def test_malformed_market_data_callbacks_fail_closed_without_logging(message_id, caplog):
    client, broker, guard = make_guard()

    process_frame(broker.client.decoder, [str(message_id), "PRIVATE_TICK_CANARY"])

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        guard.require_healthy(1)
    assert guard.healthy() is False
    assert guard.failed_message_id == message_id
    assert "PRIVATE_TICK_CANARY" not in caplog.text
    guard.restore()


@pytest.mark.parametrize("frame", [
    ["2", "6", "100", "0", "PRIVATE_SIZE_CANARY"],
    ["2", "6", "100", "0"],
])
def test_malformed_tick_size_is_rejected_without_raw_frame_logging(frame, caplog):
    client, broker, guard = make_guard()

    process_frame(broker.client.decoder, frame)

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        guard.require_healthy(1)
    assert "PRIVATE_SIZE_CANARY" not in caplog.text
    guard.restore()


def test_valid_tick_size_callback_is_preserved():
    client, broker, guard = make_guard()
    received = []
    broker.wrapper.tickSize = lambda req_id, tick_type, size: received.append((req_id, tick_type, size))

    process_frame(broker.client.decoder, ["2", "6", "100", "0", "5.0"])

    guard.require_healthy(1)
    assert received == [(100, 0, 5.0)]
    guard.restore()


@pytest.mark.parametrize("bad_value", ["nan", "inf", "-inf"])
def test_non_finite_tick_size_fails_closed_without_raw_frame_logging(bad_value, caplog):
    client, broker, guard = make_guard()

    process_frame(broker.client.decoder, ["2", "6", "100", "0", bad_value])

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

    process_frame(broker.client.decoder, fields)

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        guard.require_healthy(1)
    assert bad_value not in caplog.text
    guard.restore()


def test_malformed_historical_row_rejects_partial_response_without_blocking_quotes(caplog):
    client, broker, guard = make_guard()
    decoder = broker.client.decoder
    valid = ["17", "100", "start", "end", "1", "20261209", "1", "2", "0.5", "1.5", "100", "1.2", "1"]
    malformed = ["17", "100", "start", "end", "1", "20261209", "PRIVATE_HISTORY_CANARY", "2", "0.5", "1.5", "100", "1.2", "1"]

    process_frame(decoder, valid)
    process_frame(decoder, malformed)
    process_frame(decoder, ["52", "100", "start", "end"])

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

    process_frame(broker.client.decoder, fields)
    process_frame(broker.client.decoder, ["52", "100", "start", "end"])

    with pytest.raises(TradingValidationError, match="historical-data observation is invalid"):
        guard.require_historical_healthy(1)
    guard.require_healthy(1)
    assert bad_value not in caplog.text
    guard.restore()


def test_valid_historical_row_remains_available():
    client, broker, guard = make_guard()
    received = []
    broker.wrapper.historicalData = lambda req_id, bar: received.append((req_id, bar))

    process_frame(broker.client.decoder,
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

    process_frame(broker.client.decoder, ["17", "100", "start", "end", "5001"])

    assert received == []
    with pytest.raises(TradingValidationError, match="historical-data observation is invalid"):
        guard.require_historical_healthy(1)
    guard.restore()


def test_historical_news_row_is_collected_and_end_marker_drains_request():
    received = []
    client, broker, guard = make_guard(
        historical_news=lambda *row: received.append(row),
        historical_news_end=lambda *end: received.append(end),
    )
    guard.begin_news_request(100, 2)

    process_frame(broker.client.decoder,
        ["86", "100", "20261209 12:00:00 UTC", "BZ", "BZ$1", "Headline"]
    )
    process_frame(broker.client.decoder, ["87", "100", "0"])

    guard.require_news_healthy(1, 100)
    assert received == [
        (100, "20261209 12:00:00 UTC", "BZ", "BZ$1", "Headline"),
        (100, False),
    ]
    guard.finish_news_request(100)
    assert not guard.news_requests
    guard.restore()


def test_malformed_historical_news_after_valid_row_rejects_partial_result_without_logging(caplog):
    received = []
    client, broker, guard = make_guard(
        historical_news=lambda *row: received.append(row),
        historical_news_end=lambda *end: received.append(end),
    )
    guard.begin_news_request(100, 2)

    process_frame(broker.client.decoder,
        ["86", "100", "20261209 12:00:00 UTC", "BZ", "BZ$1", "Headline"]
    )
    process_frame(broker.client.decoder,
        ["86", "100", "invalid timestamp", "BZ", "BZ$2", "PRIVATE_NEWS_CANARY"]
    )
    process_frame(broker.client.decoder, ["87", "100", "0"])

    with pytest.raises(TradingConnectionError, match="historical-news observation is invalid"):
        guard.require_news_healthy(1, 100)
    assert len(received) == 2
    assert received[0][-1] == "Headline"
    assert received[1] == (100, False)
    assert "PRIVATE_NEWS_CANARY" not in caplog.text
    guard.finish_news_request(100)
    guard.restore()


def test_historical_news_row_limit_rejects_extra_rows_without_retaining_them():
    received = []
    client, broker, guard = make_guard(
        historical_news=lambda *row: received.append(row),
        historical_news_end=lambda *end: received.append(end),
    )
    guard.begin_news_request(100, 1)

    for article_id in ("BZ$1", "BZ$2"):
        process_frame(broker.client.decoder,
            ["86", "100", "20261209 12:00:00 UTC", "BZ", article_id, "Headline"]
        )
    process_frame(broker.client.decoder, ["87", "100", "0"])

    with pytest.raises(TradingConnectionError, match="historical-news observation is invalid"):
        guard.require_news_healthy(1, 100)
    assert len(received) == 2
    guard.finish_news_request(100)
    guard.restore()


@pytest.mark.asyncio
@pytest.mark.parametrize('request_id', [0, 100])
async def test_historical_news_client_uses_guarded_request_path(request_id):
    client, broker, guard = make_guard()
    client._settings.ib_request_timeout_seconds = 1
    client.ensure_connected = lambda: _connected()
    client.is_connected = lambda: True
    broker.client.getReqId = lambda: request_id

    def request_news(req_id, *_args):
        process_frame(broker.client.decoder, ["85", "1", "BRF", "Provider"])
        process_frame(broker.client.decoder,
            ["86", str(req_id), "20261209 12:00:00 UTC", "BZ", "BZ$1", "Headline"]
        )
        process_frame(broker.client.decoder, ["87", str(req_id), "0"])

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
        process_frame(broker.client.decoder,
            ["86", str(req_id), "20261209 12:00:00 UTC", "BZ", "BZ$1", "Headline"]
        )
        process_frame(broker.client.decoder,
            ["86", str(req_id), "invalid timestamp", "BZ", "BZ$2", "PRIVATE_NEWS_CANARY"]
        )
        process_frame(broker.client.decoder, ["87", str(req_id), "0"])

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
    process_frame(broker.client.decoder,
        ["86", "100", "20261209 12:00:00 UTC", "BZ", "BZ$1", "Late headline"]
    )
    process_frame(broker.client.decoder, ["87", "100", "0"])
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
        process_frame(broker.client.decoder, ["87", str(req_id), "0"])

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
    process_frame(broker.client.decoder, ["87", "100", "0"])
    assert not guard.news_requests
    assert client._historical_news_poisoned_generation == 1
    guard.restore()


async def _connected():
    return None


def test_valid_unrelated_decoder_callback_does_not_poison_market_data():
    client, broker, guard = make_guard()

    process_frame(broker.client.decoder, ["85", "1", "BRF", "Provider"])

    guard.require_healthy(1)
    guard.restore()


async def test_malformed_tick_blocks_market_data_request_until_reconnect():
    client, broker, guard = make_guard()

    async def connected():
        return None

    client.ensure_connected = connected
    process_frame(broker.client.decoder, ["1", "PRIVATE_TICK_CANARY"])

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        await client.request_market_data(Contract(conId=123), market_data_type=1)
    sent = []
    broker.client.reqMktData = lambda *args, **kwargs: sent.append((args, kwargs))
    assert not sent
    guard.restore()


def test_guard_restores_only_handlers_it_still_owns():
    client, broker, guard = make_guard()

    entry = broker.client.decoder._protoDispatch[1]
    replacement = type(entry)(entry.protoClass, lambda proto: None)
    broker.client.decoder._protoDispatch[1] = replacement

    guard.restore()

    assert broker.client.decoder._protoDispatch[1] is replacement
    assert broker.client.decoder._protoDispatch[21] is guard.proto_guard.originals[21]
    assert broker.client.decoder._protoDispatch[99] is guard.proto_guard.originals[99]
