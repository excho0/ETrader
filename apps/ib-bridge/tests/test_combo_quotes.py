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
    async def data(contract, *, market_data_type, signed_quotes):
        calls.append((contract, market_data_type, signed_quotes))
        ticker = Ticker(marketDataType=market_data_type)
        ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = -1, 3, 0, 5
        return ticker
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    result = await service.get_combo_quote(request())
    assert result.quote_available and result.bid == -1 and result.ask == 0
    assert result.bid_size == 3 and result.ask_size == 5 and result.data_mode == 'live'
    contract, mode, signed = calls[0]
    assert signed and mode == 1 and contract.secType == 'BAG'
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
    async def data(contract, *, market_data_type, signed_quotes):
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
    async def data(contract, *, market_data_type, signed_quotes):
        client._session_generation += 1
        return Ticker()
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.request_market_data = data
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.combo_contract_quote(request())
