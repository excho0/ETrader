import asyncio
from types import SimpleNamespace

import pytest
from ib_async import Contract, ContractDescription
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import TradingConnectionError
from app.models.trading import StockSymbolSearchRequest
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


pytestmark = pytest.mark.usefixtures('mock_contract_session')


def descriptions(count):
    return [ContractDescription(contract=Contract(conId=i + 1, symbol='ABC', secType='STK',
             primaryExchange='NYSE', currency='USD', description='Example', issuerId='issuer'),
             derivativeSecTypes=['OPT', 'WAR']) for i in range(count)]


@pytest.mark.asyncio
async def test_stock_search_returns_identity_and_explicit_truncation(connected_contract_stub):
    service = TradingService(Settings(env='test'))
    async def search(pattern):
        assert pattern == 'Acme'
        return descriptions(16)
    service._client = connected_contract_stub(search_stock_symbols=search)
    result = await service.search_stock_symbols(StockSymbolSearchRequest(pattern=' Acme ', limit=2))
    assert result.broker_returned_count == 16 and len(result.matches) == 2
    assert result.truncated_by_limit and result.broker_may_have_more
    assert result.matches[0].con_id == 1 and result.matches[0].derivative_sec_types == ['OPT', 'WAR']
    assert 'not a complete securities catalog' in result.notice


@pytest.mark.asyncio
async def test_stock_search_paces_requests_and_distinguishes_timeout_from_empty():
    client = IBGatewayClient(Settings(env='test'))
    calls = []
    async def connected(): pass
    async def matching(pattern):
        calls.append(asyncio.get_running_loop().time())
        return [] if len(calls) == 1 else None
    client.ensure_connected = connected
    client._ib = SimpleNamespace(reqMatchingSymbolsAsync=matching)
    first, second = await asyncio.gather(client.search_stock_symbols('A'), client.search_stock_symbols('B'),
                                          return_exceptions=True)
    assert first == [] and isinstance(second, TradingConnectionError)
    assert calls[1] - calls[0] >= 1.0


def test_stock_search_rejects_empty_and_control_characters():
    with pytest.raises(ValidationError):
        StockSymbolSearchRequest(pattern='  ')
    with pytest.raises(ValidationError):
        StockSymbolSearchRequest(pattern='A\nB')
    with pytest.raises(ValidationError):
        StockSymbolSearchRequest(pattern='A', limit=17)


@pytest.mark.asyncio
async def test_stock_search_preserves_other_broker_security_types(connected_contract_stub):
    service = TradingService(Settings(env='test'))
    async def search(pattern):
        return [ContractDescription(contract=Contract(conId=123, symbol='ABC.IND', secType='IND'),
                                    derivativeSecTypes=[])]
    service._client = connected_contract_stub(search_stock_symbols=search)
    result = await service.search_stock_symbols(StockSymbolSearchRequest(pattern='ABC'))
    assert result.matches[0].sec_type == 'IND'
    assert 'other security types' in result.notice
