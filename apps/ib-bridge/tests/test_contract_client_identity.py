import pytest
from ib_async import IB, Contract, ContractDetails

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.models.trading import ComboQuoteRequest, ContractDiscoveryRequest, GenericHistoryRequest
from app.services.ib_client import IBGatewayClient


def client():
    result = IBGatewayClient(Settings(env='test'))
    result._session_generation = 1
    result.is_connected = lambda: True
    async def connected(): pass
    result.ensure_connected = connected
    return result


async def test_discovery_rejects_broker_object_replacement():
    c = client()
    async def request(_contract):
        c._ib = IB()
        return [ContractDetails(contract=Contract(conId=123, secType='STK', symbol='ABC'))]
    c.ib.reqContractDetailsAsync = request
    with pytest.raises(TradingConnectionError, match='session changed'):
        await c.discover_contracts(ContractDiscoveryRequest(con_id=123))


async def test_generic_quote_never_requests_data_after_discovery_replaces_client():
    c = client()
    calls = []
    async def discover(_query):
        c._ib = IB()
        return [ContractDetails(contract=Contract(conId=123, secType='STK', symbol='ABC'))]
    async def quote(*args, **kwargs): calls.append(True)
    c.discover_contracts = discover
    c.request_market_data = quote
    with pytest.raises(TradingValidationError, match='session changed'):
        await c.generic_contract_quote(con_id=123, exchange='SMART')
    assert not calls


async def test_generic_history_never_requests_bars_after_client_replacement():
    c = client()
    calls = []
    async def discover(_query):
        c._ib = IB()
        return [ContractDetails(contract=Contract(conId=123, secType='STK', symbol='ABC'))]
    async def bars(*args, **kwargs): calls.append(True)
    c.discover_contracts = discover
    c.request_historical_bars = bars
    query = GenericHistoryRequest(contract=ContractDiscoveryRequest(con_id=123), timeframe='1 day', duration='1 M')
    with pytest.raises(TradingValidationError, match='session changed'):
        await c.generic_contract_history(query)
    assert not calls


async def test_combination_quote_rejects_client_replacement_after_data():
    c = client()
    async def discover(query):
        return [ContractDetails(contract=Contract(conId=query.con_id, secType='STK', symbol='ABC'))]
    c.discover_contracts = discover
    async def quote(*args, **kwargs):
        c._ib = IB()
        return object()
    c.request_market_data = quote
    query = ComboQuoteRequest(symbol='ABC', currency='USD', exchange='SMART', legs=[
        {'con_id': 101, 'ratio': 1, 'action': 'BUY', 'exchange': 'SMART'},
        {'con_id': 102, 'ratio': 1, 'action': 'SELL', 'exchange': 'SMART'},
    ])
    with pytest.raises(TradingValidationError, match='session changed'):
        await c.combo_contract_quote(query)
