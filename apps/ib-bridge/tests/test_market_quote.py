from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.models.trading import InstrumentContractSpec
from app.services.trading import TradingService
from app.services.ib_client import IBGatewayClient


def quote_client(market_quote):
    async def connected(): pass
    return SimpleNamespace(market_quote=market_quote, ensure_connected=connected,
                           is_connected=lambda: True, _session_generation=1)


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
    service._client = quote_client(market_quote)

    quote = await service.get_market_quote(InstrumentContractSpec(symbol="AAPL"))

    assert quote.data_mode == "delayed"
    assert quote.quote_available is True
    assert quote.has_two_sided_market is True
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
    service._client = quote_client(market_quote)

    quote = await service.get_market_quote(InstrumentContractSpec(symbol="AAPL"))

    assert quote.data_mode == "unavailable"
    assert quote.quote_available is False
    assert quote.availability_note == (
        "Market data error 10089 for symbol=AAPL | "
        "NMS is currently closed per IB trading hours"
    )


@pytest.mark.asyncio
async def test_live_last_only_quote_marks_bid_ask_incomplete() -> None:
    service = TradingService(Settings(env="test"))
    service._read_cache.clear()

    async def closed_note(_spec: InstrumentContractSpec) -> str | None:
        return None

    async def market_quote(_spec: InstrumentContractSpec) -> dict[str, object]:
        return {
            "ticker": SimpleNamespace(bid=float("nan"), ask=0, last=100.1, close=99.5),
            "data_mode": "live",
        }

    service._instrument_closed_note = closed_note  # type: ignore[method-assign]
    service._client = quote_client(market_quote)

    quote = await service.get_market_quote(InstrumentContractSpec(symbol="AAPL"))

    assert quote.data_mode == "live"
    assert quote.quote_available is True
    assert quote.has_two_sided_market is False
    assert quote.bid is None and quote.ask is None
    assert quote.last == 100.1
    assert "Bid/ask market is incomplete" in quote.availability_note


@pytest.mark.asyncio
async def test_unavailable_quote_reports_no_two_sided_market() -> None:
    service = TradingService(Settings(env="test"))
    service._read_cache.clear()

    async def closed_note(_spec: InstrumentContractSpec) -> str | None:
        return None

    async def market_quote(_spec: InstrumentContractSpec) -> dict[str, object]:
        raise ValueError("Market data unavailable")

    service._instrument_closed_note = closed_note  # type: ignore[method-assign]
    service._client = quote_client(market_quote)

    quote = await service.get_market_quote(InstrumentContractSpec(symbol="AAPL"))

    assert quote.quote_available is False
    assert quote.has_two_sided_market is False


@pytest.mark.asyncio
async def test_market_snapshot_cache_is_bound_to_connection_generation() -> None:
    service = TradingService(Settings(env="test"))
    async def closed_note(_spec): return None
    calls = []
    async def market_quote(_spec):
        calls.append(client._session_generation)
        return {"ticker": SimpleNamespace(contract=SimpleNamespace(conId=client._session_generation),
                  bid=100.0, ask=100.2, last=100.1, close=99.5), "data_mode": "live"}
    client = quote_client(market_quote)
    service._instrument_closed_note = closed_note
    service._client = client
    first = await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))
    assert first.con_id == 1
    assert (await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))).con_id == 1
    from app.core.errors import TradingValidationError
    client.is_connected = lambda: False
    with pytest.raises(TradingValidationError, match='session unavailable'):
        await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))
    client.is_connected = lambda: True
    client._session_generation = 2
    assert (await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))).con_id == 2
    assert calls == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize('point', ['venue', 'quote', 'snapshot'])
async def test_quote_observation_rejects_session_changes(point):
    from app.core.errors import TradingValidationError
    from app.models.trading import MarketQuoteResponse
    service = TradingService(Settings(env='test'))
    async def quote(_spec):
        if point == 'quote':
            service._client._session_generation += 1
        return {'ticker': SimpleNamespace(bid=1, ask=2, last=1, close=1), 'data_mode': 'live'}
    service._client = quote_client(quote)
    async def venue(_spec):
        if point == 'venue':
            service._client._session_generation += 1
        return None
    service._instrument_closed_note = venue
    if point == 'snapshot':
        async def observed(_spec):
            service._client._session_generation += 1
            return MarketQuoteResponse(symbol='ABC', exchange='SMART', currency='USD', data_mode='live')
        service.get_market_quote = observed
    with pytest.raises(TradingValidationError, match='session changed'):
        if point == 'snapshot':
            await service.get_instrument_snapshot(InstrumentContractSpec(symbol='ABC'))
        else:
            await service.get_market_quote(InstrumentContractSpec(symbol='ABC'))


@pytest.mark.asyncio
async def test_quote_can_complete_after_single_request_timeout():
    import asyncio
    service = TradingService(Settings(env='test', ib_market_data_timeout_seconds=0.01))
    async def closed_note(_spec): return None
    async def delayed_quote(_spec):
        await asyncio.sleep(1.1)  # Longer than the old outer budget of 1.01 seconds.
        return {'ticker': SimpleNamespace(bid=100, ask=101, last=100, close=99), 'data_mode': 'delayed'}
    service._instrument_closed_note = closed_note
    service._client = quote_client(delayed_quote)
    result = await service.get_market_quote(InstrumentContractSpec(symbol='AAPL'))
    assert result.data_mode == 'delayed' and result.quote_available


@pytest.mark.asyncio
async def test_venue_lookup_timeout_does_not_discard_quote():
    import asyncio
    service = TradingService(Settings(env='test', ib_market_data_timeout_seconds=0.01))
    async def closed_note(_spec): await asyncio.sleep(2)
    async def quote(_spec):
        return {'ticker': SimpleNamespace(bid=100, ask=101, last=100, close=99), 'data_mode': 'delayed'}
    service._instrument_closed_note = closed_note
    service._client = quote_client(quote)
    result = await service.get_market_quote(InstrumentContractSpec(symbol='AAPL'))
    assert result.data_mode == 'delayed' and result.quote_available


@pytest.mark.asyncio
async def test_quote_deadline_cancels_hung_broker_request(monkeypatch):
    import asyncio
    service = TradingService(Settings(env='test'))
    monkeypatch.setattr(TradingService, 'quote_request_timeout_seconds', property(lambda self: 0.01))
    cancelled = []
    async def closed_note(_spec): return None
    async def hung_quote(_spec):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    service._instrument_closed_note = closed_note
    service._client = quote_client(hung_quote)
    result = await service.get_market_quote(InstrumentContractSpec(symbol='AAPL'))
    assert result.data_mode == 'unavailable' and not result.quote_available and cancelled == [True]


@pytest.mark.asyncio
async def test_quote_receipt_times_are_per_side_and_subscription():
    import asyncio
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.5))
    ticker = Ticker(contract=Contract(conId=10), bid=99, ask=101, close=100)
    client._remember_ticker_metadata(ticker, {
        'bid_received_at': 'from-old-subscription', 'ask_received_at': 'from-old-subscription',
        'bid_received_price': 1, 'ask_received_price': 1, 'errors': [],
    })
    ib = SimpleNamespace(errorEvent=Event(), wrapper=SimpleNamespace(tickers={}, ticker2ReqId={'mktData': {ticker: 1}}),
                         reqMarketDataType=lambda _: None, cancelMktData=lambda _: None)
    async def emit():
        await asyncio.sleep(0.02)
        assert client.ticker_side_receipt(ticker, 'bid') == (None, None)
        assert client.ticker_side_receipt(ticker, 'ask') == (None, None)
        ticker.ticks = [SimpleNamespace(tickType=9)]  # Previous close, not a current bid or ask.
        ticker.updateEvent.emit(ticker)
        assert client.ticker_side_receipt(ticker, 'bid') == (None, None)
        assert client.ticker_side_receipt(ticker, 'ask') == (None, None)
        ticker.ticks = [SimpleNamespace(tickType=1, price=99)]
        ticker.updateEvent.emit(ticker)
        first_bid, _ = client.ticker_side_receipt(ticker, 'bid')
        await asyncio.sleep(0.02)
        ticker.ticks = [SimpleNamespace(tickType=0), SimpleNamespace(tickType=2, price=101)]
        ticker.updateEvent.emit(ticker)
        assert client.ticker_side_receipt(ticker, 'bid')[0] == first_bid
        assert client.ticker_side_receipt(ticker, 'ask')[0] > first_bid
    def request(*_):
        asyncio.create_task(emit())
        return ticker
    ib.reqMktData = request
    client._ib = ib
    async def connected(): pass
    client.ensure_connected = connected
    result = await client.request_market_data(ticker.contract, market_data_type=1)
    assert client.ticker_side_receipt(result, 'bid')[0]
    assert client.ticker_side_receipt(result, 'ask')[0]
    assert len(ticker.updateEvent) == 0


@pytest.mark.asyncio
async def test_delayed_price_ticks_never_supply_live_receipt_times():
    import asyncio
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.05))
    ticker = Ticker(contract=Contract(conId=10), bid=99, ask=101, marketDataType=3)
    ib = SimpleNamespace(errorEvent=Event(), wrapper=SimpleNamespace(tickers={}, ticker2ReqId={'mktData': {ticker: 1}}),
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
    assert client.ticker_side_receipt(result, 'bid') == (None, None)
    assert client.ticker_side_receipt(result, 'ask') == (None, None)
    assert len(ticker.updateEvent) == 0


def test_mutated_price_does_not_inherit_previous_tick_timestamp():
    from datetime import UTC, datetime
    stamp = datetime.now(UTC)
    ticker = SimpleNamespace(bid=101)
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(ticker_side_receipt=lambda _ticker, _side: (stamp, 100))
    assert service._ticker_side_received_at(ticker, 'bid') is None
    ticker.bid = 100
    assert service._ticker_side_received_at(ticker, 'bid') == stamp


@pytest.mark.asyncio
async def test_cancelled_quote_request_unsubscribes_and_removes_listener():
    import asyncio
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=2))
    ticker = Ticker(contract=Contract(conId=10))
    cancelled = []
    client._ib = SimpleNamespace(errorEvent=Event(), wrapper=SimpleNamespace(tickers={}, ticker2ReqId={'mktData': {ticker: 1}}),
        reqMarketDataType=lambda _: None, reqMktData=lambda *_: ticker, cancelMktData=lambda contract: cancelled.append(contract))
    async def connected(): pass
    client.ensure_connected = connected
    task = asyncio.create_task(client.request_market_data(ticker.contract, market_data_type=1))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled == [ticker.contract] and len(ticker.updateEvent) == 0


@pytest.mark.asyncio
async def test_reused_broker_ticker_cannot_supply_a_new_delayed_quote():
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.01))
    contract = Contract(conId=10)
    old = Ticker(contract=contract, bid=99, ask=101, last=100, close=98, marketDataType=1)
    old.modelGreeks = object()
    wrapper = SimpleNamespace(tickers={hash(contract): old}, ticker2ReqId={'mktData': {}})
    def request(*_):
        ticker = wrapper.tickers.setdefault(hash(contract), Ticker(contract=contract))
        wrapper.ticker2ReqId['mktData'][ticker] = 2
        return ticker
    def cancel(_):
        wrapper.ticker2ReqId['mktData'].clear()
    client._ib = SimpleNamespace(errorEvent=Event(), wrapper=wrapper, reqMarketDataType=lambda _: None,
                                 reqMktData=request, cancelMktData=cancel)
    async def connected(): pass
    client.ensure_connected = connected
    result = await client.request_market_data(contract, market_data_type=3)
    assert result is not old and result.bid is None and result.last is None
    assert result.modelGreeks is None and result.marketDataType == 3
    assert not client.ticker_has_value(result)
    wrapper.tickers[hash(contract)].bid = 200
    assert result.bid is None  # Later ticks cannot mutate a returned observation.


@pytest.mark.asyncio
async def test_existing_active_market_data_subscription_is_not_replaced():
    from eventkit import Event
    from ib_async import Contract, Ticker
    from app.core.errors import TradingValidationError

    client = IBGatewayClient(Settings(env='test'))
    contract = Contract(conId=10)
    ticker = Ticker(contract=contract)
    client._ib = SimpleNamespace(errorEvent=Event(),
        wrapper=SimpleNamespace(tickers={hash(contract): ticker}, ticker2ReqId={'mktData': {ticker: 1}}))
    async def connected(): pass
    client.ensure_connected = connected
    with pytest.raises(TradingValidationError, match='already active'):
        await client.request_market_data(contract, market_data_type=3)


@pytest.mark.asyncio
async def test_ib_async_31_subscription_registry_is_used_for_market_data_identity():
    from ib_async import Contract, IB
    from ib_async._subscriptions import MktDataSub

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.05))
    ib = IB()
    contract = Contract(conId=10, secType='STK', symbol='ABC', exchange='SMART', currency='USD')
    cancelled = []
    ib.reqMarketDataType = lambda _market_data_type: None
    ib.client.cancelMktData = lambda req_id: cancelled.append(req_id)

    async def connected():
        return None

    def request(*_args, **_kwargs):
        ticker = ib.wrapper.subscriptions.get_or_create_ticker(contract)
        ticker.bid = 99.0
        ticker.ask = 101.0
        ib.wrapper.subscriptions.add(MktDataSub(reqId=22, contract=contract, ticker=ticker))
        return ticker

    ib.reqMktData = request
    client.ensure_connected = connected
    client._ib = ib

    result = await client.request_market_data(contract, market_data_type=3)

    assert result.bid == 99.0 and result.ask == 101.0
    assert cancelled == [22]
    assert ib.wrapper.subscriptions.ticker_for_contract(contract) is None


@pytest.mark.asyncio
async def test_ib_async_31_missing_market_data_subscription_id_fails_closed():
    from ib_async import Contract, IB, Ticker
    from app.core.errors import TradingConnectionError

    client = IBGatewayClient(Settings(env='test'))
    ib = IB()
    contract = Contract(conId=10, secType='STK', symbol='ABC', exchange='SMART', currency='USD')
    cancelled = []
    ib.reqMarketDataType = lambda _market_data_type: None
    ib.reqMktData = lambda *_args, **_kwargs: Ticker(contract=contract)
    ib.cancelMktData = lambda _contract: cancelled.append(_contract)
    client._ib = ib

    async def connected():
        return None

    client.ensure_connected = connected

    with pytest.raises(TradingConnectionError, match='subscription identity'):
        await client.request_market_data(contract, market_data_type=3)
    assert cancelled == [contract]


@pytest.mark.asyncio
async def test_delayed_fallback_notice_does_not_prevent_later_ticks():
    import asyncio
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.6))
    contract = Contract(conId=10)
    ticker = Ticker(contract=contract)
    event = Event()
    wrapper = SimpleNamespace(tickers={}, ticker2ReqId={'mktData': {ticker: 1}})
    async def emit():
        await asyncio.sleep(0.01)
        event.emit(1, 10167, 'Delayed data fallback', contract)
        await asyncio.sleep(0.25)
        ticker.bid, ticker.bidSize = 99, 1
        ticker.ticks = [SimpleNamespace(tickType=66, price=99)]
        ticker.updateEvent.emit(ticker)
    def request(*_):
        asyncio.create_task(emit())
        return ticker
    client._ib = SimpleNamespace(errorEvent=event, wrapper=wrapper, reqMarketDataType=lambda _: None,
                                 reqMktData=request, cancelMktData=lambda _: None)
    async def connected(): pass
    client.ensure_connected = connected
    result = await client.request_market_data(contract, market_data_type=3)
    assert result.bid == 99 and result.marketDataType == 3


@pytest.mark.asyncio
async def test_market_broker_error_payload_is_not_retained_or_exposed(caplog):
    import asyncio
    import logging
    from eventkit import Event
    from ib_async import Contract, Ticker

    secret = 'PRIVATE_BROKER_CANARY_0123456789'
    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.3))
    contract = Contract(conId=10, symbol='ABC', exchange='SMART')
    ticker = Ticker(contract=contract)
    event = Event()
    async def emit():
        await asyncio.sleep(0.01)
        event.emit(1, 354, secret, contract)
    def request(*_):
        asyncio.create_task(emit())
        return ticker
    client._ib = SimpleNamespace(errorEvent=event,
        wrapper=SimpleNamespace(tickers={}, ticker2ReqId={'mktData': {ticker: 1}}),
        reqMarketDataType=lambda _: None, reqMktData=request, cancelMktData=lambda _: None)
    async def connected(): pass
    client.ensure_connected = connected
    with caplog.at_level(logging.INFO, logger='uvicorn.app.ib'):
        snapshot = await client.request_market_data(contract, market_data_type=3)
    assert client.market_data_errors(snapshot) == [(354, 'Broker details withheld')]
    assert secret not in repr(client.market_data_errors(snapshot))
    assert secret not in caplog.text
    with pytest.raises(ValueError, match='Market data error 354') as error:
        await client.request_delayed_market_data_with_retry(contract, symbol='ABC')
    assert secret not in str(error.value)


@pytest.mark.asyncio
async def test_retry_never_exposes_raw_text_even_if_a_ticker_is_supplied():
    from ib_async import Contract
    secret = 'PRIVATE_BROKER_CANARY_0123456789'
    client = IBGatewayClient(Settings(env='test'))
    async def request(*args, **kwargs):
        return SimpleNamespace(bid=float('nan'), ask=float('nan'), last=float('nan'),
                               close=float('nan'), _etrader_market_data_errors=[(354, secret)])
    client.request_market_data = request
    with pytest.raises(ValueError, match='Market data error 354') as error:
        await client.request_delayed_market_data_with_retry(Contract(symbol='ABC'), symbol='ABC')
    assert secret not in str(error.value)


@pytest.mark.asyncio
async def test_subscription_exception_is_sanitized(caplog):
    import logging
    from eventkit import Event
    from ib_async import Contract
    from app.core.errors import TradingConnectionError

    secret = 'PRIVATE_SUBSCRIPTION_CANARY'
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    def subscribe(*args): raise RuntimeError(secret)
    client.ensure_connected = connected
    client._ib = SimpleNamespace(errorEvent=Event(), wrapper=SimpleNamespace(tickers={}, ticker2ReqId={}),
        reqMarketDataType=lambda _: None, reqMktData=subscribe)
    with caplog.at_level(logging.WARNING), pytest.raises(TradingConnectionError) as error:
        await client.request_market_data(Contract(conId=10), market_data_type=1)
    assert secret not in str(error.value) and secret not in caplog.text


@pytest.mark.asyncio
async def test_unsubscribe_exception_is_not_logged(caplog):
    import logging
    from eventkit import Event
    from ib_async import Contract, Ticker

    secret = 'PRIVATE_UNSUBSCRIPTION_CANARY'
    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.01))
    contract = Contract(conId=10)
    ticker = Ticker(contract=contract)
    async def connected(): pass
    def cancel(*args): raise RuntimeError(secret)
    client.ensure_connected = connected
    client._ib = SimpleNamespace(errorEvent=Event(), wrapper=SimpleNamespace(tickers={}, ticker2ReqId={'mktData': {ticker: 1}}),
        reqMarketDataType=lambda _: None, reqMktData=lambda *_: ticker, cancelMktData=cancel)
    with caplog.at_level(logging.WARNING):
        await client.request_market_data(contract, market_data_type=3)
    assert secret not in caplog.text
