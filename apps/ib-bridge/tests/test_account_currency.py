from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def row(tag, value, currency, account='DU123'):
    return SimpleNamespace(tag=tag, value=str(value), currency=currency, account=account)


async def risk_snapshot(rows):
    service = TradingService(Settings(env='test'))
    async def summary(): return rows
    async def empty(): return []
    async def accounts(): return sorted({item.account for item in rows if item.account != 'All'})
    async def observe(*, account): return await summary(), datetime.now(UTC)
    service._client = SimpleNamespace(account_summary=summary, observe_account_summary=observe, positions=empty, open_trades=empty, connected_mode='paper',
                                      managed_accounts=accounts, _session_generation=1, is_connected=lambda: True)
    return await service.get_account_risk_snapshot()


async def test_explicit_base_currency_selects_scoped_values_regardless_of_order():
    rows = [row('RealCurrency', 'ILS', 'BASE'), row('NetLiquidation', 900, 'USD'),
            row('NetLiquidation', 3000, 'ILS'), row('BuyingPower', 100, 'USD'),
            row('BuyingPower', 4000, 'ILS'), row('GrossPositionValue', 200, 'ILS'), row('Cushion', .5, '')]
    for data in (rows, list(reversed(rows))):
        result = await risk_snapshot(data)
        assert result.base_currency == 'ILS' and result.net_liquidation == 3000
        assert result.buying_power == 4000 and result.gross_position_value == 200 and result.cushion == .5


@pytest.mark.parametrize('invalid_value', ['', None, 'US'])
async def test_invalid_explicit_base_currency_does_not_fall_back_to_net_liquidation(invalid_value):
    rows = [row('RealCurrency', invalid_value, 'BASE'), row('NetLiquidation', 3000, 'ILS')]
    result = await risk_snapshot(rows)
    assert result.base_currency is None and result.net_liquidation is None


async def test_base_sentinel_falls_back_to_single_net_liquidation_currency():
    rows = [row('RealCurrency', 'BASE', 'BASE'), row('NetLiquidation', 3000, 'ILS')]
    result = await risk_snapshot(rows)
    assert result.base_currency == 'ILS' and result.net_liquidation == 3000


async def test_duplicate_identical_explicit_base_currency_is_unambiguous():
    rows = [row('RealCurrency', 'ILS', 'BASE'), row('RealCurrency', 'ILS', 'BASE'),
            row('NetLiquidation', 3000, 'ILS')]
    result = await risk_snapshot(rows)
    assert result.base_currency == 'ILS' and result.net_liquidation == 3000


async def test_ambiguous_currency_or_accounts_are_not_guessed():
    ambiguous = [row('NetLiquidation', 3000, 'ILS'), row('NetLiquidation', 900, 'USD')]
    result = await risk_snapshot(ambiguous)
    assert result.base_currency is None and result.net_liquidation is None
    multi_account = [row('NetLiquidation', 3000, 'ILS'), row('NetLiquidation', 4000, 'ILS', 'DU456')]
    result = await risk_snapshot(multi_account)
    assert result.account is None and result.net_liquidation is None


async def test_missing_base_currency_metric_never_falls_back_to_foreign_currency():
    rows = [row('NetLiquidation', 3000, 'ILS'), row('BuyingPower', 900, 'USD'),
            row('GrossPositionValue', 100, 'USD')]
    result = await risk_snapshot(rows)
    assert result.base_currency == 'ILS' and result.buying_power is None and result.gross_position_value is None


async def test_conflicting_duplicate_base_amount_is_unavailable():
    rows = [row('NetLiquidation', 3000, 'ILS'), row('NetLiquidation', 4000, 'ILS')]
    result = await risk_snapshot(rows)
    assert result.base_currency == 'ILS' and result.net_liquidation is None


def test_conflicting_scoped_exchange_rates_do_not_fall_back_to_all():
    rows = [row('NetLiquidation', 3000, 'ILS'), row('ExchangeRate', 3, 'USD'),
            row('ExchangeRate', 4, 'USD'), row('ExchangeRate', 3.5, 'USD', 'All')]
    assert TradingService._exchange_rate_to_base(rows, 'DU123', 'USD') is None
    assert TradingService._exchange_rate_to_base([rows[0], rows[-1]], 'DU123', 'USD') == 3.5
    assert TradingService._exchange_rate_to_base(rows + [row('NetLiquidation', 1, 'ILS', 'DU456')], 'DU123', 'USD') is None


async def test_partial_summary_does_not_select_one_of_multiple_managed_accounts():
    service = TradingService(Settings(env='test'))
    async def summary(): return [row('NetLiquidation', 1000, 'USD')]
    async def empty(): return []
    async def accounts(): return ['DU123', 'DU456']
    service._client = SimpleNamespace(account_summary=summary, positions=empty, open_trades=empty,
        connected_mode='paper', managed_accounts=accounts, _session_generation=1, is_connected=lambda: True)
    result = await service.get_account_risk_snapshot()
    assert result.account is None and result.net_liquidation is None
    assert result.position_count is None and result.open_order_count is None


async def test_risk_counts_are_account_scoped_and_missing_identity_is_unknown():
    service = TradingService(Settings(env='test'))
    async def summary(): return [row('NetLiquidation', 1000, 'USD')]
    async def positions(): return [SimpleNamespace(account='DU123'), SimpleNamespace(account='DU999')]
    orders = [SimpleNamespace(order=SimpleNamespace(account='DU123')), SimpleNamespace(order=SimpleNamespace(account=''))]
    async def trades(): return orders
    async def accounts(): return ['DU123']
    async def observe(*, account): return await summary(), datetime.now(UTC)
    service._client = SimpleNamespace(account_summary=summary, observe_account_summary=observe, positions=positions, open_trades=trades,
        connected_mode='paper', managed_accounts=accounts, _session_generation=1, is_connected=lambda: True)
    result = await service.get_account_risk_snapshot()
    assert result.position_count == 1 and result.open_order_count is None
    orders.pop()
    assert (await service.get_account_risk_snapshot()).open_order_count == 1


@pytest.mark.parametrize('method', ['get_account_risk_snapshot', 'get_portfolio_risk_snapshot'])
@pytest.mark.parametrize('change', ['generation', 'accounts', 'disconnected'])
async def test_risk_snapshot_rejects_session_changes(method, change):
    service = TradingService(Settings(env='test'))
    calls = []
    client = SimpleNamespace(connected_mode='paper', _session_generation=1, connected=True)
    async def accounts():
        calls.append(True)
        return ['DU123', 'DU456'] if change == 'accounts' and len(calls) > 1 else ['DU123']
    async def summary():
        if change == 'generation':
            client._session_generation += 1
        if change == 'disconnected':
            client.connected = False
        return [row('NetLiquidation', 1000, 'USD')]
    async def empty(): return []
    async def observe(*, account): return await summary(), datetime.now(UTC)
    client.managed_accounts, client.account_summary, client.observe_account_summary = accounts, summary, observe
    client.positions = client.portfolio = client.open_trades = empty
    client.is_connected = lambda: client.connected
    service._client = client
    with pytest.raises(TradingValidationError, match='session changed'):
        await getattr(service, method)()


async def test_percent_sizing_rejects_foreign_only_buying_power():
    import pytest
    from app.core.errors import TradingValidationError
    from app.models.trading import CashSizingRequest

    rows = [row('NetLiquidation', 3000, 'ILS'), row('BuyingPower', 5000, 'USD'),
            row('ExchangeRate', 3.3, 'USD', 'All')]
    service = TradingService(Settings(env='test'))
    async def summary(): return rows
    async def accounts(): return ['DU123']
    async def observe(*, account): return rows, None
    service._client = SimpleNamespace(account_summary=summary, observe_account_summary=observe, managed_accounts=accounts,
                                      _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingValidationError, match='Buying power is unavailable'):
        await service.get_cash_sizing(CashSizingRequest(symbol='AAPL', currency='USD', reference_price=10,
                                                        budget_type='buying_power_percent', budget_value=10))


@pytest.mark.parametrize('value, expected', [(-1, None), ('nan', None), ('inf', None), (0, 0), (250, 250)])
async def test_gross_position_value_must_be_a_nonnegative_finite_magnitude(value, expected):
    result = await risk_snapshot([row('NetLiquidation', 1000, 'USD'), row('GrossPositionValue', value, 'USD')])
    assert result.gross_position_value == expected


async def test_account_risk_uses_correlated_rows_never_the_conflicting_cache():
    service = TradingService(Settings(env='test'))
    timestamp = datetime.now(UTC)
    async def accounts(): return ['DU123']
    async def observe(*, account):
        assert account == 'DU123'
        return [row('NetLiquidation', 1000, 'USD'), row('GrossPositionValue', 100, 'USD')], timestamp
    async def stale_cache():
        pytest.fail('Cached account summary must not be used')
    async def empty(): return []
    service._client = SimpleNamespace(managed_accounts=accounts, observe_account_summary=observe,
        account_summary=stale_cache, positions=empty, open_trades=empty, connected_mode='paper',
        _session_generation=1, is_connected=lambda: True)
    result = await service.get_account_risk_snapshot()
    assert result.net_liquidation == 1000 and result.gross_position_value == 100
    assert result.summary_source == 'request_scoped' and result.summary_observed_at == timestamp
    assert result.broker_value_freshness_verified is False


async def test_failed_correlated_observation_does_not_fall_back_to_cache():
    from app.core.errors import TradingConnectionError
    service = TradingService(Settings(env='test'))
    async def accounts(): return ['DU123']
    async def observe(*, account): raise TradingConnectionError('snapshot failed')
    async def stale_cache(): pytest.fail('Cached account summary must not be used')
    service._client = SimpleNamespace(managed_accounts=accounts, observe_account_summary=observe,
        account_summary=stale_cache, _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingConnectionError, match='snapshot failed'):
        await service.get_account_risk_snapshot()


async def test_single_account_risk_rejects_naive_observation_timestamp():
    service = TradingService(Settings(env='test'))
    async def accounts(): return ['DU123']
    async def observe(*, account): return [], datetime(2026, 1, 1)
    service._client = SimpleNamespace(managed_accounts=accounts, observe_account_summary=observe,
        _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingValidationError, match='observation time'):
        await service.get_account_risk_snapshot()
