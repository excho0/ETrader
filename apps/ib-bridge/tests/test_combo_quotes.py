import pytest
from ib_async import Ticker
from pydantic import ValidationError

from app.core.config import Settings
from app.models.trading import ComboQuoteRequest
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def request():
    return ComboQuoteRequest(symbol='SPY', currency='usd', exchange='smart', legs=[
        {'con_id': 10, 'ratio': 1, 'action': 'BUY', 'exchange': 'smart'},
        {'con_id': 20, 'ratio': 2, 'action': 'SELL', 'exchange': 'smart'},
    ])


@pytest.mark.asyncio
async def test_combo_quote_preserves_leg_identity_and_signed_sized_prices():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    calls = []
    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        calls.append((contract, market_data_type, signed_quotes, require_sized_sides))
        ticker = Ticker(marketDataType=market_data_type)
        ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = -1, 3, 0, 5
        return ticker
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    result = await service.get_combo_quote(request())
    assert result.quote_available and result.bid == -1 and result.ask == 0
    assert result.bid_size == 3 and result.ask_size == 5 and result.data_mode == 'live'
    contract, mode, signed, sized = calls[0]
    assert signed and sized and mode == 1 and contract.secType == 'BAG'
    assert [(leg.conId, leg.ratio, leg.action, leg.exchange) for leg in contract.comboLegs] == [
        (10, 1, 'BUY', 'SMART'), (20, 2, 'SELL', 'SMART')]
    assert [leg.con_id for leg in result.legs] == [10, 20]
    assert 'freshness' in result.notice


@pytest.mark.asyncio
async def test_combo_quote_fallback_and_unsized_sentinel():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    calls = []
    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        calls.append(market_data_type)
        ticker = Ticker(marketDataType=market_data_type)
        ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = -1, 0, 0, 0
        return ticker
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    result = await service.get_combo_quote(request())
    assert calls == [1, 3] and not result.quote_available
    assert result.bid is None and result.ask is None and result.data_mode == 'unavailable'
    assert result.availability_note


def test_combo_quote_requires_explicit_valid_legs():
    with pytest.raises(ValidationError):
        ComboQuoteRequest(symbol='SPY', currency='USD', exchange='SMART', legs=[])
    with pytest.raises(ValidationError):
        ComboQuoteRequest(symbol='SPY', currency='USD', exchange='SMART', legs=[
            {'con_id': 10, 'ratio': 1, 'action': 'BUY', 'exchange': 'SMART'},
            {'con_id': 20, 'ratio': 0, 'action': 'SELL', 'exchange': 'SMART'}])


@pytest.mark.asyncio
async def test_combo_quote_rejects_reconnect():
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        client._session_generation += 1
        return Ticker()
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.request_market_data = data
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.combo_contract_quote(request())


@pytest.mark.asyncio
async def test_combo_subscription_waits_for_sized_side_after_close():
    import asyncio
    from types import SimpleNamespace
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.6))
    contract = Contract(secType='BAG', symbol='SPY', exchange='SMART', currency='USD')
    ticker = Ticker(contract=contract, close=9.0)
    wrapper = SimpleNamespace(tickers={}, ticker2ReqId={'mktData': {ticker: 7}})
    async def emit():
        await asyncio.sleep(0.03)
        ticker.bid, ticker.bidSize = -1.25, 3
        ticker.ticks = [SimpleNamespace(tickType=66, price=-1.25)]
        ticker.updateEvent.emit(ticker)
    def subscribe(*_):
        asyncio.create_task(emit())
        return ticker
    client._ib = SimpleNamespace(errorEvent=Event(), wrapper=wrapper, reqMarketDataType=lambda _: None,
                                 reqMktData=subscribe, cancelMktData=lambda _: None)
    async def connected(): pass
    client.ensure_connected = connected
    result = await client.request_market_data(contract, market_data_type=3, signed_quotes=True,
                                              require_sized_sides=True)
    assert result.bid == -1.25 and result.bidSize == 3
    assert len(ticker.updateEvent) == 0


def test_combo_quote_api_requires_read_scope():
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings
    from ib_async import Contract, Ticker

    contract = Contract(secType='BAG', symbol='SPY', currency='USD', exchange='SMART')
    async def quote(query):
        ticker = Ticker()
        ticker.bid, ticker.bidSize = -1, 2
        return contract, ticker, 'delayed', None
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(combo_contract_quote=quote)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, env='test', auth_enabled=True,
                                                               auth_agent_token='read-only-test-token')
    payload = request().model_dump()
    with TestClient(app) as http:
        assert http.post('/trading/contracts/combo-quote', json=payload).status_code == 401
        response = http.post('/trading/contracts/combo-quote', json=payload,
                             headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200
    assert response.json()['bid'] == -1 and response.json()['bid_size'] == 2
    assert response.json()['data_mode'] == 'delayed'
