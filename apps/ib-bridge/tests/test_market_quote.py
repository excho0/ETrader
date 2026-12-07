from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.models.trading import InstrumentContractSpec
from app.services.trading import TradingService
from app.services.ib_client import IBGatewayClient


def test_unset_and_nonpositive_ticker_prices_do_not_count_as_quotes() -> None:
    ticker = SimpleNamespace(bid=-1, ask=0, last=float("nan"), close=-1)
    assert not IBGatewayClient.ticker_has_value(ticker)
    ticker.ask = 10
    assert IBGatewayClient.ticker_has_value(ticker)
    assert TradingService._normalize_positive_price(-1) is None


@pytest.mark.asyncio
async def test_closed_venue_still_returns_delayed_quote_when_market_data_exists() -> None:
    service = TradingService(Settings(env="test"))
    service._read_cache.clear()

    async def closed_note(_spec: InstrumentContractSpec) -> str | None:
        return "NMS is currently closed per IB trading hours"

    async def market_quote(_spec: InstrumentContractSpec) -> dict[str, object]:
        return {
            "ticker": SimpleNamespace(bid=100.0, ask=100.2, last=100.1, close=99.5),
            "data_mode": "delayed",
        }

    service._instrument_closed_note = closed_note  # type: ignore[method-assign]
    service._client = SimpleNamespace(market_quote=market_quote)

    quote = await service.get_market_quote(InstrumentContractSpec(symbol="AAPL"))

    assert quote.data_mode == "delayed"
    assert quote.quote_available is True
    assert quote.last == 100.1
    assert quote.availability_note == "NMS is currently closed per IB trading hours"


@pytest.mark.asyncio
async def test_closed_venue_note_is_preserved_when_quote_unavailable() -> None:
    service = TradingService(Settings(env="test"))
    service._read_cache.clear()

    async def closed_note(_spec: InstrumentContractSpec) -> str | None:
        return "NMS is currently closed per IB trading hours"

    async def market_quote(_spec: InstrumentContractSpec) -> dict[str, object]:
        raise ValueError("Market data error 10089 for symbol=AAPL")

    service._instrument_closed_note = closed_note  # type: ignore[method-assign]
    service._client = SimpleNamespace(market_quote=market_quote)

    quote = await service.get_market_quote(InstrumentContractSpec(symbol="AAPL"))

    assert quote.data_mode == "unavailable"
    assert quote.quote_available is False
    assert quote.availability_note == (
        "Market data error 10089 for symbol=AAPL | "
        "NMS is currently closed per IB trading hours"
    )


@pytest.mark.asyncio
async def test_market_snapshot_cache_is_bound_to_connection_generation() -> None:
    service = TradingService(Settings(env="test"))
    async def closed_note(_spec): return None
    calls = []
    async def market_quote(_spec):
        calls.append(client._session_generation)
        return {"ticker": SimpleNamespace(contract=SimpleNamespace(conId=client._session_generation),
                  bid=100.0, ask=100.2, last=100.1, close=99.5), "data_mode": "live"}
    client = SimpleNamespace(market_quote=market_quote, _session_generation=1)
    service._instrument_closed_note = closed_note
    service._client = client
    first = await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))
    assert first.con_id == 1
    assert (await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))).con_id == 1
    client._session_generation = 2
    assert (await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))).con_id == 2
    assert calls == [1, 2]


@pytest.mark.asyncio
async def test_quote_receipt_times_are_per_side_and_subscription():
    import asyncio
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.5))
    ticker = Ticker(contract=Contract(conId=10), bid=99, ask=101, close=100)
    ticker._etrader_bid_received_at = 'from-old-subscription'
    ticker._etrader_ask_received_at = 'from-old-subscription'
    ib = SimpleNamespace(errorEvent=Event(), wrapper=SimpleNamespace(ticker2ReqId={'mktData': {ticker: 1}}),
                         reqMarketDataType=lambda _: None, cancelMktData=lambda _: None)
    async def emit():
        await asyncio.sleep(0.02)
        assert ticker._etrader_bid_received_at is None and ticker._etrader_ask_received_at is None
        ticker.ticks = [SimpleNamespace(tickType=9)]  # Previous close, not a current bid or ask.
        ticker.updateEvent.emit(ticker)
        assert ticker._etrader_bid_received_at is None and ticker._etrader_ask_received_at is None
        ticker.ticks = [SimpleNamespace(tickType=1, price=99)]
        ticker.updateEvent.emit(ticker)
        first_bid = ticker._etrader_bid_received_at
        await asyncio.sleep(0.02)
        ticker.ticks = [SimpleNamespace(tickType=0), SimpleNamespace(tickType=2, price=101)]
        ticker.updateEvent.emit(ticker)
        assert ticker._etrader_bid_received_at == first_bid
        assert ticker._etrader_ask_received_at > first_bid
    def request(*_):
        asyncio.create_task(emit())
        return ticker
    ib.reqMktData = request
    client._ib = ib
    async def connected(): pass
    client.ensure_connected = connected
    result = await client.request_market_data(ticker.contract, market_data_type=1)
    assert result._etrader_bid_received_at and result._etrader_ask_received_at
    assert len(ticker.updateEvent) == 0


@pytest.mark.asyncio
async def test_delayed_price_ticks_never_supply_live_receipt_times():
    import asyncio
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.05))
    ticker = Ticker(contract=Contract(conId=10), bid=99, ask=101, marketDataType=3)
    ib = SimpleNamespace(errorEvent=Event(), wrapper=SimpleNamespace(ticker2ReqId={'mktData': {ticker: 1}}),
                         reqMarketDataType=lambda _: None, cancelMktData=lambda _: None)
    async def emit():
        await asyncio.sleep(0.01)
        ticker.ticks = [SimpleNamespace(tickType=66), SimpleNamespace(tickType=67)]
        ticker.updateEvent.emit(ticker)
    def request(*_):
        asyncio.create_task(emit())
        return ticker
    ib.reqMktData = request
    client._ib = ib
    async def connected(): pass
    client.ensure_connected = connected
    result = await client.request_market_data(ticker.contract, market_data_type=1)
    assert result._etrader_bid_received_at is None and result._etrader_ask_received_at is None
    assert len(ticker.updateEvent) == 0


def test_mutated_price_does_not_inherit_previous_tick_timestamp():
    from datetime import UTC, datetime
    stamp = datetime.now(UTC)
    ticker = SimpleNamespace(bid=101, _etrader_bid_received_price=100, _etrader_bid_received_at=stamp)
    assert TradingService._ticker_side_received_at(ticker, 'bid') is None
    ticker.bid = 100
    assert TradingService._ticker_side_received_at(ticker, 'bid') == stamp


@pytest.mark.asyncio
async def test_cancelled_quote_request_unsubscribes_and_removes_listener():
    import asyncio
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=2))
    ticker = Ticker(contract=Contract(conId=10))
    cancelled = []
    client._ib = SimpleNamespace(errorEvent=Event(), wrapper=SimpleNamespace(ticker2ReqId={'mktData': {ticker: 1}}),
        reqMarketDataType=lambda _: None, reqMktData=lambda *_: ticker, cancelMktData=lambda contract: cancelled.append(contract))
    async def connected(): pass
    client.ensure_connected = connected
    task = asyncio.create_task(client.request_market_data(ticker.contract, market_data_type=1))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled == [ticker.contract] and len(ticker.updateEvent) == 0
