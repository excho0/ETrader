from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from ib_async import AccountValue

from app.core.errors import TradingValidationError
from app.services.risk.cash_exposure import estimate_cash_exposure
from app.services.risk.fx_quote_observation import FxQuoteObservation


def row(currency, value, tag='CashBalance', account='DU123'):
    return AccountValue(account, tag, value, currency, '')


def quote(now):
    return FxQuoteObservation(account='DU123', session_generation=1, from_currency='USD',
        to_currency='ILS', con_id=123, contract_base='USD', contract_quote='ILS',
        exchange='IDEALPRO', bid=3.4, ask=3.5, bid_received_at=now, ask_received_at=now,
        estimated_conversion_rate=3.5, inverse=False)


def estimate(rows, quotes, now):
    return estimate_cash_exposure(tuple(rows), quotes, account='DU123', base_currency='ILS',
        generation=1, max_age_seconds=10, now=now)


def test_signed_and_gross_exposure_remain_non_authorizing():
    now = datetime.now(UTC)
    result = estimate([row('ILS', '100'), row('USD', '-10'), row('BASE', '999'),
                       row('USD', '999', 'TotalCashBalance')], {'USD': quote(now)}, now)
    assert result.signed_base == Decimal('65')
    assert result.gross_absolute_base == Decimal('135')
    assert result.currency_count == 2
    assert not result.authorizes_execution and not result.completeness_verified
    assert not result.broker_freshness_verified


def test_inverse_quote_uses_conservative_bid():
    now = datetime.now(UTC)
    inverse = replace(quote(now), inverse=True, contract_base='ILS', contract_quote='USD',
                      bid=0.25, ask=0.3)
    assert estimate([row('USD', '10')], {'USD': inverse}, now).gross_absolute_base == 40


@pytest.mark.parametrize('rows', [
    [row('USD', '1'), row('USD', '1')], [row('USD', 'NaN')],
    [row('USD', '1', account='DU999')], [row('usd', '1')], [],
])
def test_ambiguous_cash_rows_rejected(rows):
    with pytest.raises(TradingValidationError):
        estimate(rows, {}, datetime.now(UTC))


@pytest.mark.parametrize('change', [
    {'account': 'DU999'}, {'session_generation': 2}, {'from_currency': 'EUR'},
    {'to_currency': 'EUR'}, {'bid': 4}, {'ask': float('nan')}, {'con_id': 0},
    {'contract_base': 'EUR'}, {'bid_received_at': datetime(2000, 1, 1, tzinfo=UTC)},
    {'ask_received_at': datetime(2999, 1, 1, tzinfo=UTC)},
])
def test_invalid_conversion_rejected(change):
    now = datetime.now(UTC)
    with pytest.raises(TradingValidationError):
        estimate([row('USD', '1')], {'USD': replace(quote(now), **change)}, now)


def test_missing_quote_and_unrelated_quote_rejected():
    now = datetime.now(UTC)
    with pytest.raises(TradingValidationError):
        estimate([row('USD', '1')], {}, now)
    with pytest.raises(TradingValidationError):
        estimate([row('ILS', '1')], {'USD': quote(now)}, now)
    assert estimate([row('USD', '0')], {}, now).gross_absolute_base == 0
