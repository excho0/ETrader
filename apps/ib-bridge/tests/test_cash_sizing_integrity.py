from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import CashSizingRequest
from app.services.trading import TradingService


def request(**changes):
    return CashSizingRequest(**({'symbol': 'ABC', 'currency': 'USD', 'reference_price': 0.1,
                                 'budget_type': 'cash', 'budget_value': 1} | changes))


async def test_fixed_cash_sizing_is_offline_and_uses_exact_decimal_ratio():
    service = TradingService(Settings(env='test'))
    result = await service.get_cash_sizing(request())
    assert result.max_whole_shares == 10 and result.account is None
    assert result.budget_currency == 'USD' and result.quantity_unit == 'shares'
    assert 'not a risk approval' in result.notice


@pytest.mark.parametrize('change', ['accounts', 'generation', 'disconnected'])
async def test_percentage_sizing_rejects_changed_session(change):
    service = TradingService(Settings(env='test'))
    client = SimpleNamespace(_session_generation=1, connected=True)
    calls = []
    async def accounts():
        calls.append(True)
        return ['DU123', 'DU456'] if change == 'accounts' and len(calls) > 1 else ['DU123']
    async def summary():
        if change == 'generation':
            client._session_generation += 1
        if change == 'disconnected':
            client.connected = False
        return [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='USD', value='1000')]
    client.managed_accounts, client.account_summary = accounts, summary
    client.is_connected = lambda: client.connected
    service._client = client
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_cash_sizing(request(budget_type='net_liquidation_percent'))


async def test_percentage_sizing_rejects_partial_multiple_accounts():
    service = TradingService(Settings(env='test'))
    async def accounts(): return ['DU123', 'DU456']
    service._client = SimpleNamespace(managed_accounts=accounts)
    with pytest.raises(TradingValidationError, match='exactly one managed account'):
        await service.get_cash_sizing(request(budget_type='net_liquidation_percent'))


@pytest.mark.parametrize('values', [
    {'reference_price': 1e-300, 'budget_value': 1e300},
    {'current_position': float(2**53)},
    {'instrument_type': 'forex', 'symbol': 'BADPAIR'},
    {'currency': 'INVALID'},
])
async def test_unrepresentable_or_invalid_input_fails_closed(values):
    service = TradingService(Settings(env='test'))
    with pytest.raises(TradingValidationError):
        await service.get_cash_sizing(request(**values))
