from types import SimpleNamespace


from app.core.config import Settings
from app.services.trading import TradingService


def row(tag, value, currency, account='DU123'):
    return SimpleNamespace(tag=tag, value=str(value), currency=currency, account=account)


async def risk_snapshot(rows):
    service = TradingService(Settings(env='test'))
    async def summary(): return rows
    async def empty(): return []
    service._client = SimpleNamespace(account_summary=summary, positions=empty, open_trades=empty, connected_mode='paper')
    return await service.get_account_risk_snapshot()


async def test_explicit_base_currency_selects_scoped_values_regardless_of_order():
    rows = [row('RealCurrency', 'ILS', 'BASE'), row('NetLiquidation', 900, 'USD'),
            row('NetLiquidation', 3000, 'ILS'), row('BuyingPower', 100, 'USD'),
            row('BuyingPower', 4000, 'ILS'), row('GrossPositionValue', 200, 'ILS'), row('Cushion', .5, '')]
    for data in (rows, list(reversed(rows))):
        result = await risk_snapshot(data)
        assert result.base_currency == 'ILS' and result.net_liquidation == 3000
        assert result.buying_power == 4000 and result.gross_position_value == 200 and result.cushion == .5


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


async def test_percent_sizing_rejects_foreign_only_buying_power():
    import pytest
    from app.core.errors import TradingValidationError
    from app.models.trading import CashSizingRequest

    rows = [row('NetLiquidation', 3000, 'ILS'), row('BuyingPower', 5000, 'USD'),
            row('ExchangeRate', 3.3, 'USD', 'All')]
    service = TradingService(Settings(env='test'))
    async def summary(): return rows
    service._client = SimpleNamespace(account_summary=summary)
    with pytest.raises(TradingValidationError, match='Buying power is unavailable'):
        await service.get_cash_sizing(CashSizingRequest(symbol='AAPL', currency='USD', reference_price=10,
                                                        budget_type='buying_power_percent', budget_value=10))
