from types import SimpleNamespace

import pytest
from ib_async import Contract, Ticker

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import (BrokerMarginPreviewRequest, ComboHistoryRequest, ComboQuoteRequest,
    ContractDiscoveryRequest, GenericContractQuoteRequest, GenericHistoryRequest, OptionChainRequest,
    StockSymbolSearchRequest)
from app.services.trading import TradingService


def combo(cls):
    return cls(symbol='ABC', currency='USD', exchange='SMART', legs=[
        {'con_id': 1, 'ratio': 1, 'action': 'BUY', 'exchange': 'SMART'},
        {'con_id': 2, 'ratio': 1, 'action': 'SELL', 'exchange': 'SMART'},
    ])


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'client_method', 'argument', 'reply'), [
    ('discover_contracts', 'discover_contracts', ContractDiscoveryRequest(con_id=1), []),
    ('search_stock_symbols', 'search_stock_symbols', StockSymbolSearchRequest(pattern='ABC'), []),
    ('broker_margin_preview', 'broker_margin_preview', BrokerMarginPreviewRequest(con_id=1, exchange='SMART',
        account='DU123', action='BUY', quantity=1, limit_price=1), (Contract(conId=1), object())),
    ('get_generic_contract_quote', 'generic_contract_quote', GenericContractQuoteRequest(con_id=1, exchange='SMART'),
        (Contract(conId=1), Ticker(), 'live', None)),
    ('get_combo_quote', 'combo_contract_quote', combo(ComboQuoteRequest), (Contract(), Ticker(), 'live', None)),
    ('get_option_chains', 'option_chains', OptionChainRequest(underlying_con_id=1, underlying_exchange='SMART'),
        (Contract(conId=1), [])),
    ('get_combo_history', 'combo_contract_history', combo(ComboHistoryRequest), (Contract(), [])),
    ('get_generic_history', 'generic_contract_history', GenericHistoryRequest(contract=ContractDiscoveryRequest(con_id=1)),
        (Contract(conId=1), [])),
    ('get_market_rule', 'market_rule', 1, []),
])
async def test_contract_observations_reject_reconnect(method, client_method, argument, reply):
    service = TradingService(Settings(env='test'))
    client = SimpleNamespace(_session_generation=1, connected=True)
    async def connected(): pass
    async def accounts(): return ['DU123']
    async def request(*args, **kwargs):
        client._session_generation += 1
        return reply
    client.ensure_connected = connected
    client.is_connected = lambda: client.connected
    client.managed_accounts = accounts
    setattr(client, client_method, request)
    service._client = client
    with pytest.raises(TradingValidationError, match='session changed'):
        await getattr(service, method)(argument)


@pytest.mark.asyncio
async def test_margin_preview_rejects_account_list_change():
    service = TradingService(Settings(env='test'))
    calls = []
    async def connected(): pass
    async def accounts():
        calls.append(True)
        return ['DU123'] if len(calls) == 1 else ['DU123', 'DU456']
    async def preview(query): return Contract(conId=1), object()
    service._client = SimpleNamespace(ensure_connected=connected, is_connected=lambda: True, _session_generation=1,
                                      managed_accounts=accounts, broker_margin_preview=preview)
    request = BrokerMarginPreviewRequest(con_id=1, exchange='SMART', account='DU123', action='BUY', quantity=1, limit_price=1)
    with pytest.raises(TradingValidationError, match='account list changed'):
        await service.broker_margin_preview(request)


@pytest.mark.asyncio
async def test_disconnected_contract_observation_never_calls_broker_operation():
    service = TradingService(Settings(env='test'))
    async def connected(): pass
    async def discover(query): raise AssertionError('operation must not run')
    service._client = SimpleNamespace(ensure_connected=connected, is_connected=lambda: False,
                                      _session_generation=1, discover_contracts=discover)
    with pytest.raises(TradingValidationError, match='session unavailable'):
        await service.discover_contracts(ContractDiscoveryRequest(con_id=1))
