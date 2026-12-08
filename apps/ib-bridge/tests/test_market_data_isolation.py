from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.services.ib_client import IBGatewayClient


@pytest.mark.asyncio
async def test_quote_receipt_times_are_per_side_and_subscription():
    import asyncio
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.5))
    ticker = Ticker(contract=Contract(conId=10), bid=99, ask=101, close=100)
    ticker._etrader_bid_received_at = 'from-old-subscription'
    ticker._etrader_ask_received_at = 'from-old-subscription'
    ib = SimpleNamespace(errorEvent=Event(), wrapper=SimpleNamespace(tickers={}, ticker2ReqId={'mktData': {ticker: 1}}),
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
    assert result._etrader_bid_received_at is None and result._etrader_ask_received_at is None
    assert len(ticker.updateEvent) == 0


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
    import math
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
    assert result is not old and math.isnan(result.bid) and math.isnan(result.last)
    assert result.modelGreeks is None and result.marketDataType == 3
    assert not client.ticker_has_value(result)
    wrapper.tickers[hash(contract)].bid = 200
    assert math.isnan(result.bid)  # Later ticks cannot mutate a returned observation.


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
    assert snapshot._etrader_market_data_errors == [(354, 'Broker details withheld')]
    assert secret not in repr(snapshot._etrader_market_data_errors)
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
