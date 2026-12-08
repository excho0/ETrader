from datetime import UTC, datetime

import pytest

from app.models.trading import BrokerExecutionObservation, BrokerExecutionSnapshot
from app.services.risk.broker_intake import compare_stock_observations, ingest_stock_observations
from app.services.risk.daily_ledger import DailyExposureLedger, LedgerError

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


@pytest.fixture
def ledger(tmp_path):
    result = DailyExposureLedger(str(tmp_path / 'ledger.sqlite'), broker_mode='paper')
    result.configure('DU1', 'USD', 'America/New_York')
    return result


def execution(execution_id, **updates):
    values = dict(execution_id=execution_id, account='DU1', contract_id=7, security_type='STK', symbol='ABC',
                  local_symbol='ABC', trading_class='NMS', contract_exchange='SMART', execution_exchange='NYSE',
                  expiry='', currency='USD', multiplier='', side='BOT', quantity='2', price='5',
                  pending_price_revision=False, executed_at=NOW.isoformat())
    values.update(updates)
    return BrokerExecutionObservation(**values)


def snapshot(*rows, **updates):
    values = dict(account='DU1', broker_mode='paper', observed_at=NOW, observed_count=len(rows), truncated=False, executions=list(rows))
    values.update(updates)
    return BrokerExecutionSnapshot(**values)


def test_empty_comparison_never_claims_reconciliation(ledger):
    result = compare_stock_observations(ledger, snapshot(), account='DU1')
    assert result['observed_count'] == result['local_total_count'] == 0
    assert not result['history_complete'] and not result['reconciled'] and not result['authorizes_live_execution']
    assert 'not reconciliation' in result['notice']
    assert result['broker_observed_at'] == NOW.isoformat()


def test_compares_exact_missing_conflicting_and_unobserved_without_writing(ledger):
    original = snapshot(execution('match.01'), execution('conflict.01'), execution('local-only.01'))
    ingest_stock_observations(ledger, original, account='DU1')
    before = ledger.snapshot('DU1', NOW)
    observed = snapshot(execution('match.01'), execution('conflict.01', quantity='5', price='2'), execution('new.01'))
    result = compare_stock_observations(ledger, observed, account='DU1')
    assert result['exact_evidence_count'] == 1 and result['conflicting_count'] == 1
    assert result['observed_not_recorded_count'] == 1 and result['local_not_observed_count'] == 1
    assert result['local_total_count'] == 3 and result['observed_count'] == 3
    assert result['conflicting_sample'] == ['conflict.01'] and result['observed_not_recorded_sample'] == ['new.01']
    assert ledger.snapshot('DU1', NOW) == before
    assert not result['reconciled'] and not result['authorizes_live_execution']


def test_corrections_and_duplicate_ids_are_never_silently_compared(ledger):
    ingest_stock_observations(ledger, snapshot(execution('old.01')), account='DU1')
    for observed in (snapshot(execution('old.02')), snapshot(execution('x.01'), execution('x.02')),
                     snapshot(execution('x.01'), execution('x.01'))):
        with pytest.raises(LedgerError):
            compare_stock_observations(ledger, observed, account='DU1')
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 10_000_000


def test_truncation_account_and_unsupported_products_fail_closed(ledger):
    cases = [(snapshot(execution('a.01'), truncated=True), 'DU1'),
             (snapshot(execution('a.01'), observed_count=2), 'DU1'),
             (snapshot(execution('a.01'), observed_at=datetime(2026, 12, 8, 12)), 'DU1'),
             (snapshot(execution('a.01')), 'DU2'),
             (snapshot(execution('a.01', security_type='OPT')), 'DU1'),
             (snapshot(execution('a.01', pending_price_revision=None)), 'DU1')]
    for observed, account in cases:
        with pytest.raises(LedgerError):
            compare_stock_observations(ledger, observed, account=account)


def test_missing_samples_are_bounded_and_count_is_preserved(ledger):
    result = compare_stock_observations(ledger, snapshot(*(execution(f'id-{i}.01') for i in range(51))), account='DU1')
    assert result['observed_not_recorded_count'] == 51
    assert len(result['observed_not_recorded_sample']) == 50 and result['samples_truncated']
    assert not result['reconciled']


def test_comparison_rejects_snapshot_with_unknown_or_different_mode(ledger):
    for mode in ('live', None):
        with pytest.raises(LedgerError, match='broker mode'):
            compare_stock_observations(ledger, snapshot(execution('x.01'), broker_mode=mode), account='DU1')


def test_comparison_rejects_future_execution_without_modifying_ledger(ledger):
    ingest_stock_observations(ledger, snapshot(execution('stored.01')), account='DU1')
    before = ledger.snapshot('DU1', NOW)
    future = execution('future.01', executed_at='2026-12-09T00:00:00+00:00')
    with pytest.raises(LedgerError, match='later than its observation'):
        compare_stock_observations(ledger, snapshot(execution('stored.01'), future), account='DU1')
    assert ledger.snapshot('DU1', NOW) == before
