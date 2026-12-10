from datetime import UTC, datetime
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
    async def observe(*, account): return await summary(), None
    client.managed_accounts, client.observe_account_summary = accounts, observe
    client.is_connected = lambda: client.connected
    service._client = client
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_cash_sizing(request(budget_type='net_liquidation_percent'))


async def test_percentage_sizing_rejects_partial_multiple_accounts():
    service = TradingService(Settings(env='test'))
    async def accounts(): return ['DU123', 'DU456']
    service._client = SimpleNamespace(managed_accounts=accounts, _session_generation=1, is_connected=lambda: True)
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


async def test_percentage_uses_correlated_account_values_and_live_fx_quote(monkeypatch):
    service = TradingService(Settings(env='test'))
    def row(tag, value, currency, account='DU123'):
        return SimpleNamespace(account=account, tag=tag, currency=currency, value=str(value))
    async def accounts(): return ['DU123']
    async def observe(*, account):
        return [row('NetLiquidation', 10000, 'ILS'), row('BuyingPower', 6000, 'ILS')], None
    async def cached(): pytest.fail('must not use the shared account-summary cache for FX')
    async def fx_quote(client, *, account, from_currency, to_currency):
        assert (account, from_currency, to_currency) == ('DU123', 'USD', 'ILS')
        now = datetime.now(UTC)
        return SimpleNamespace(session_generation=1, estimated_conversion_rate=4.0, con_id=12345,
            bid_received_at=now, ask_received_at=now, inverse=False)
    service._client = SimpleNamespace(managed_accounts=accounts, observe_account_summary=observe,
        account_summary=cached, _session_generation=1, is_connected=lambda: True)
    monkeypatch.setattr('app.services.trading.observe_fx_quote', fx_quote)
    result = await service.get_cash_sizing(request(budget_type='buying_power_percent', budget_value=10, reference_price=10))
    assert result.notional_budget == 150 and result.max_whole_shares == 15
    assert result.budget_currency == 'USD' and result.fx_conversion_rate == 4.0
    assert result.fx_conversion_source == 'live_paper_quote'


async def test_percentage_never_falls_back_to_cached_account_values():
    from app.core.errors import TradingConnectionError
    service = TradingService(Settings(env='test'))
    async def accounts(): return ['DU123']
    async def observe(*, account): raise TradingConnectionError('observation failed')
    async def cached(): pytest.fail('must not fall back to cached values')
    service._client = SimpleNamespace(managed_accounts=accounts, observe_account_summary=observe,
        account_summary=cached, _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingConnectionError, match='observation failed'):
        await service.get_cash_sizing(request(budget_type='net_liquidation_percent'))


async def test_percentage_never_falls_back_to_cached_fx_when_live_quote_is_unavailable(monkeypatch):
    service = TradingService(Settings(env='test'))
    async def accounts(): return ['DU123']
    async def observe(*, account):
        assert account == 'DU123'
        return [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='ILS', value='1000')], datetime.now(UTC)
    async def cached(): pytest.fail('must not use the shared account-summary cache for FX')
    async def no_quote(*_args, **_kwargs):
        raise TradingValidationError('FX contract unavailable')
    service._client = SimpleNamespace(managed_accounts=accounts, observe_account_summary=observe,
        account_summary=cached, _session_generation=1, is_connected=lambda: True)
    monkeypatch.setattr('app.services.trading.observe_fx_quote', no_quote)
    with pytest.raises(TradingValidationError, match='contract unavailable'):
        await service.get_cash_sizing(request(budget_type='net_liquidation_percent'))
