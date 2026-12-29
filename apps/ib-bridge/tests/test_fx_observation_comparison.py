from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from ib_async import AccountValue

from app.core.errors import TradingValidationError
from app.services.account_multi_observer import AccountMultiObservation
from app.services.risk.fx_observation_comparison import compare_fx_observations


def row(tag, value, currency, *, account='DU123', model=''):
    return AccountValue(account, tag, value, currency, model)


def observations():
    now = datetime.now(UTC)
    left = AccountMultiObservation(account='DU123', rows=(row('CashBalance', '1.00', 'EUR'),
        row('TotalCashBalance', '-10', 'USD'), row('ExchangeRate', '1.25', 'EUR')),
        session_generation=1, observer_session_id='a' * 32, request_id=123, ledger_only=True,
        observed_at=now - timedelta(seconds=2), account_ready_key_seen=False, end_marker_seen=True)
    right = replace(left, rows=(row('CashBalance', '1.0', 'EUR'), row('TotalCashBalance', '-11', 'USD'),
        row('ExchangeRate', '1.250', 'EUR')), request_id=124, ledger_only=False,
        observed_at=now - timedelta(seconds=1))
    return left, right


def compare(left, right, **changes):
    args = dict(account='DU123', session_generation=1, max_age_seconds=30, max_separation_seconds=5)
    args.update(changes)
    return compare_fx_observations(left, right, **args)


def test_exact_decimal_comparison_reports_counts_only_without_authority():
    left, right = observations()
    result = compare(left, right)
    assert result.counts['CashBalance']['matched'] == 1
    assert result.counts['TotalCashBalance']['different'] == 1
    assert result.counts['ExchangeRate']['matched'] == 1
    assert not result.completeness_verified and not result.broker_value_freshness_verified
    assert result.ledger_end_marker_seen and result.full_end_marker_seen
    assert not result.independently_corroborated and not result.authorizes_execution
    assert all(secret not in repr(result) for secret in ('DU123', 'EUR', 'USD', '1.25', '-10'))


def test_duplicates_are_ambiguous_and_missing_keys_are_not_zero():
    left, right = observations()
    left = replace(left, rows=left.rows + (left.rows[0], row('CashBalance', '0', 'JPY')))
    right = replace(right, rows=right.rows + (row('CashBalance', '2', 'GBP'),))
    counts = compare(left, right).counts['CashBalance']
    assert counts == {'matched': 0, 'different': 0, 'ledger_only': 1, 'full_only': 1, 'ambiguous': 1}


def test_zero_is_a_valid_request_identity_for_fx_observation():
    left, right = observations()
    result = compare(replace(left, request_id=0), right)

    assert result.counts['CashBalance']['matched'] == 1
    assert not result.authorizes_execution


def test_base_rows_and_unrelated_tags_are_not_compared_and_empty_is_not_proof():
    left, right = observations()
    left = replace(left, rows=(row('CashBalance', '100', 'BASE'), row('Unknown', 'SECRET', 'EUR')))
    right = replace(right, rows=())
    result = compare(left, right)
    assert all(sum(v.values()) == 0 for v in result.counts.values())
    assert not result.completeness_verified and not result.authorizes_execution


def test_ledger_prefixed_tags_are_kept_separate_from_account_level_tags():
    left, right = observations()
    left = replace(left, rows=(row('CashBalance', '10', 'USD'),))
    right = replace(right, rows=(row('$LEDGER-CashBalance', '10', 'USD'),))
    result = compare(left, right)

    assert result.counts['CashBalance']['ledger_only'] == 1
    assert result.counts['$LEDGER-CashBalance']['full_only'] == 1
    assert result.counts['CashBalance']['matched'] == 0
    assert result.counts['$LEDGER-CashBalance']['matched'] == 0
    assert not result.completeness_verified and not result.authorizes_execution


def test_identical_ledger_prefixed_rows_compare_as_exact_decimals():
    left, right = observations()
    left = replace(left, rows=(row('$LEDGER-CashBalance', '1.00', 'EUR'),))
    right = replace(right, rows=(row('$LEDGER-CashBalance', '1', 'EUR'),))
    result = compare(left, right)

    assert result.counts['$LEDGER-CashBalance']['matched'] == 1
    assert result.counts['CashBalance']['matched'] == 0
    assert not result.completeness_verified and not result.authorizes_execution


@pytest.mark.parametrize('changes', [
    {'account': 'DU999'}, {'session_generation': 2}, {'observer_session_id': 'b' * 32},
    {'observer_session_id': ''}, {'request_id': 123}, {'request_id': True},
    {'ledger_only': True}, {'observed_at': datetime.now(UTC) + timedelta(days=1)},
    {'observed_at': datetime.now(UTC) - timedelta(days=1)}, {'observed_at': datetime(2020, 1, 1)},
])
def test_identity_or_time_ambiguity_is_rejected(changes):
    left, right = observations()
    with pytest.raises(TradingValidationError):
        compare(left, replace(right, **changes))


@pytest.mark.parametrize('bad_row', [
    row('CashBalance', '1', 'EUR', account='DU999'), row('CashBalance', '1', 'EUR', model='model'),
    row('CashBalance', '1', 'eur'), row('CashBalance', '1', 'EU'), row('CashBalance', 'nan', 'EUR'),
    row('CashBalance', '1_000', 'EUR'), row('CashBalance', ' 1', 'EUR'), row('CashBalance', '1' * 129, 'EUR'),
    row('ExchangeRate', '0', 'EUR'), row('ExchangeRate', '-1', 'EUR'), row('ExchangeRate', 'Infinity', 'EUR'),
])
def test_invalid_or_ambiguous_rows_fail_closed(bad_row):
    left, right = observations()
    with pytest.raises(TradingValidationError):
        compare(replace(left, rows=(bad_row,)), right)


def test_sequential_receipt_bound_does_not_claim_broker_freshness():
    left, right = observations()
    with pytest.raises(TradingValidationError):
        compare(left, right, max_separation_seconds=.5)
    with pytest.raises(TradingValidationError):
        compare(left, right, max_age_seconds=float('nan'))
    with pytest.raises(TradingValidationError):
        compare(left, right, max_age_seconds=10 ** 1000)
    assert not compare(left, right).broker_value_freshness_verified


def test_incomplete_stream_without_account_update_end_marker_is_rejected():
    left, right = observations()
    with pytest.raises(TradingValidationError, match='completion'):
        compare(left, replace(right, end_marker_seen=False))


@pytest.mark.parametrize('value', ['0', '-1', 'NaN', 'Infinity'])
def test_ledger_prefixed_exchange_rates_require_positive_finite_values(value):
    left, right = observations()
    with pytest.raises(TradingValidationError, match='numeric data'):
        compare(replace(left, rows=(row('$LEDGER-ExchangeRate', value, 'EUR'),)), right)


@pytest.mark.parametrize('value', ['1e999999999', '1e-999999999', '0e999999999', '1e129'])
def test_extreme_decimal_exponents_are_rejected(value):
    left, right = observations()
    with pytest.raises(TradingValidationError, match='numeric data'):
        compare(replace(left, rows=(row('CashBalance', value, 'EUR'),)), right)


def test_bounded_scientific_notation_compares_exactly():
    left, right = observations()
    left = replace(left, rows=(row('CashBalance', '1e2', 'EUR'),))
    right = replace(right, rows=(row('CashBalance', '100.00', 'EUR'),))
    assert compare(left, right).counts['CashBalance']['matched'] == 1
