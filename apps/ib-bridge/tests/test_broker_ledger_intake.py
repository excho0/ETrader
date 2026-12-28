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


def execution(execution_id='e.01', **updates):
    values = dict(execution_id=execution_id, account='DU1', contract_id=7, security_type='STK', symbol='ABC',
                  local_symbol='ABC', trading_class='NMS', contract_exchange='SMART', execution_exchange='NYSE',
                  expiry='', currency='USD', multiplier='', side='BOT', quantity='1.000001', price='2.000001',
                  pending_price_revision=False, executed_at=NOW.isoformat())
    values.update(updates)
    return BrokerExecutionObservation(**values)


def snapshot(*rows, **updates):
    values = dict(account='DU1', broker_mode='paper', observed_at=NOW, observed_count=len(rows), truncated=False, executions=list(rows))
    values.update(updates)
    return BrokerExecutionSnapshot(**values)


def test_ingests_stock_in_base_currency_with_conservative_rounding_and_replay(ledger):
    data = snapshot(execution())
    assert ingest_stock_observations(ledger, data, account='DU1') == 1
    assert ingest_stock_observations(ledger, data, account='DU1') == 1
    result = ledger.snapshot('DU1', NOW)
    assert result['filled_micros'] == 2_000_004
    assert result['reconciled'] is False and result['authorizes_live_execution'] is False


@pytest.mark.parametrize('updates', [
    {'security_type':'OPT'}, {'currency':'EUR'}, {'contract_id':None}, {'multiplier':'100'},
    {'pending_price_revision':None}, {'pending_price_revision':True}, {'account':'DU2'},
    {'price':'-1'}, {'price':'NaN'}, {'quantity':'0'}, {'quantity':'1e99999'},
    {'side':'UNKNOWN'}, {'executed_at':'2026-12-08T12:00:00'},
])
def test_unsupported_or_uncertain_execution_rejects_entire_snapshot(ledger, updates):
    data = snapshot(execution('good.01'), execution('bad.01', **updates))
    with pytest.raises(LedgerError):
        ingest_stock_observations(ledger, data, account='DU1')
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 0


def test_truncation_and_account_mismatch_fail_without_writing(ledger):
    for data, account in [(snapshot(execution(), truncated=True), 'DU1'),
                          (snapshot(execution(), observed_count_is_lower_bound=True), 'DU1'),
                          (snapshot(execution(), observed_count=2), 'DU1'),
                          (snapshot(execution()), 'DU2')]:
        with pytest.raises(LedgerError):
            ingest_stock_observations(ledger, data, account=account)
        with pytest.raises(LedgerError):
            compare_stock_observations(ledger, data, account=account)
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 0


def test_duplicate_execution_ids_reject_entire_snapshot_without_writing(ledger):
    duplicate = execution('same.01')
    data = snapshot(duplicate, duplicate)
    with pytest.raises(LedgerError, match='Duplicate execution IDs'):
        ingest_stock_observations(ledger, data, account='DU1')
    with pytest.raises(LedgerError, match='Duplicate execution IDs'):
        compare_stock_observations(ledger, data, account='DU1')
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 0


def test_corrections_roll_back_prior_rows_in_same_snapshot(ledger):
    data = snapshot(execution('new.01'), execution('corrected.01'), execution('corrected.02'))
    with pytest.raises(LedgerError, match='corrections'):
        ingest_stock_observations(ledger, data, account='DU1')
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 0


async def test_broker_service_observation_flows_to_ledger_without_authorizing(ledger):
    from types import SimpleNamespace
    from app.core.config import Settings
    from app.services.trading import TradingService

    contract = SimpleNamespace(secType='STK', conId=7, symbol='ABC', currency='USD', multiplier='',
                               localSymbol='ABC', tradingClass='NMS', exchange='SMART')
    order_fill = SimpleNamespace(acctNumber='DU1', execId='observed.01', clientId=1, orderId=2, permId=3,
                                 orderRef='ref', shares=2, price=10, side='BOT', time=NOW,
                                 pendingPriceRevision=False, exchange='NYSE')
    async def managed(): return ['DU1']
    async def request(*, account):
        assert account == 'DU1'
        return [SimpleNamespace(contract=contract, execution=order_fill)], True
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(managed_accounts=managed, request_execution_snapshot=request,
                                       _session_generation=1, is_connected=lambda: True, connected_mode='paper', ib=object())
    observed = await service.get_broker_execution_snapshot()
    assert ingest_stock_observations(ledger, observed, account='DU1') == 1
    state = ledger.snapshot('DU1', NOW)
    assert state['filled_micros'] == 20_000_000
    assert not observed.history_complete and not state['reconciled'] and not state['authorizes_live_execution']


def test_same_notional_different_execution_evidence_is_not_replay(ledger):
    first = execution('same.01', quantity='2', price='5', contract_id=7)
    ingest_stock_observations(ledger, snapshot(first), account='DU1')
    for changed in (execution('same.01', quantity='5', price='2', contract_id=7),
                    execution('same.01', quantity='2', price='5', contract_id=8)):
        with pytest.raises(LedgerError, match='evidence differs'):
            ingest_stock_observations(ledger, snapshot(execution('new.01'), changed), account='DU1')
        assert ledger.snapshot('DU1', NOW)['filled_micros'] == 10_000_000


def test_recorded_evidence_survives_restart_and_legacy_is_not_upgraded_silently(ledger):
    import json
    import sqlite3
    first = execution('same.01', quantity='2', price='5')
    ingest_stock_observations(ledger, snapshot(first), account='DU1')
    reopened = DailyExposureLedger(ledger.path, broker_mode='paper')
    assert ingest_stock_observations(reopened, snapshot(first), account='DU1') == 1
    with sqlite3.connect(ledger.path) as db:
        stored = db.execute('SELECT evidence_json FROM exposure_fill_evidence WHERE account=? AND execution_id=?',
                            ('DU1', 'same.01')).fetchone()
    assert json.loads(stored[0])['quantity'] == '2'
    reopened.record_fill('DU1', 'legacy.01', None, '10', NOW)
    with pytest.raises(LedgerError, match='evidence differs or is unavailable'):
        ingest_stock_observations(reopened, snapshot(execution('legacy.01', quantity='2', price='5')), account='DU1')
    assert reopened.snapshot('DU1', NOW)['filled_micros'] == 20_000_000


def test_invalid_or_downgraded_evidence_cannot_change_ledger(ledger):
    from app.services.risk.daily_ledger import ExposureFill
    with pytest.raises(LedgerError, match='evidence is invalid'):
        ledger.record_fills('DU1', [ExposureFill('bad.01', None, '1', NOW, '{"v": NaN}')])
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 0
    ingest_stock_observations(ledger, snapshot(execution('stored.01', quantity='2', price='5')), account='DU1')
    with pytest.raises(LedgerError, match='evidence differs'):
        ledger.record_fill('DU1', 'stored.01', None, '10', NOW)
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 10_000_000


def test_snapshot_mode_must_match_ledger_before_any_write(ledger):
    for mode in ('live', None):
        with pytest.raises(LedgerError, match='broker mode'):
            ingest_stock_observations(ledger, snapshot(execution(), broker_mode=mode), account='DU1')
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 0


def test_future_execution_rejects_entire_batch_across_trading_day(ledger):
    future = execution('future.01', executed_at='2026-12-09T05:00:00+00:00')
    with pytest.raises(LedgerError, match='later than its observation'):
        ingest_stock_observations(ledger, snapshot(execution('good.01'), future), account='DU1')
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 0
    assert ledger.snapshot('DU1', datetime(2026, 12, 9, 12, tzinfo=UTC))['filled_micros'] == 0


def test_execution_ordering_compares_instants_not_timezone_strings(ledger):
    same_instant = execution('same.01', executed_at='2026-12-08T07:00:00-05:00')
    assert ingest_stock_observations(ledger, snapshot(same_instant), account='DU1') == 1
    later_instant = execution('later.01', executed_at='2026-12-08T07:00:00.000001-05:00')
    with pytest.raises(LedgerError, match='later than its observation'):
        ingest_stock_observations(ledger, snapshot(later_instant), account='DU1')


@pytest.mark.parametrize('updates', [
    {'expiry': '20270115'}, {'right': 'P'}, {'strike': '100'},
    {'combo_legs_truncated': True}, {'combo_legs_observed_count': 2},
    {'delta_neutral': {'contract_id': 1, 'delta': 0.5, 'price': 10}},
])
def test_stock_rejects_derivative_or_combo_terms(ledger, updates):
    with pytest.raises(LedgerError, match='contract terms'):
        ingest_stock_observations(ledger, snapshot(execution('good.01'), execution('bad.01', **updates)), account='DU1')
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 0


@pytest.mark.parametrize('field', ['contract_exchange', 'execution_exchange'])
def test_exchange_change_is_not_an_identical_execution(ledger, field):
    ingest_stock_observations(ledger, snapshot(execution()), account='DU1')
    with pytest.raises(LedgerError, match='evidence differs'):
        ingest_stock_observations(ledger, snapshot(execution(**{field: 'OTHER'})), account='DU1')


def test_account_ledger_rejects_model_scoped_execution(ledger):
    data = snapshot(execution('good.01'), execution('model.01', model_code='MODEL'))
    with pytest.raises(LedgerError, match='model'):
        ingest_stock_observations(ledger, data, account='DU1')
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 0


def test_oversized_snapshot_rejected_before_processing(ledger):
    data = snapshot(*([execution()] * 2001))
    with pytest.raises(LedgerError, match='inconsistent snapshot'):
        ingest_stock_observations(ledger, data, account='DU1')
    assert ledger.snapshot('DU1', NOW)['filled_micros'] == 0


@pytest.mark.parametrize("value", [" 1", "1 ", "+1", "1_000", "１", "1,000", "1.", ".5", "1\n"])
@pytest.mark.parametrize("field", ["quantity", "price"])
def test_non_broker_numeric_syntax_rejects_entire_snapshot(ledger, field, value):
    data = snapshot(execution("good.01"), execution("bad.01", **{field: value}))
    with pytest.raises(LedgerError):
        ingest_stock_observations(ledger, data, account="DU1")
    with pytest.raises(LedgerError):
        compare_stock_observations(ledger, data, account="DU1")
    assert ledger.snapshot("DU1", NOW)["filled_micros"] == 0


def test_scientific_decimal_broker_values_are_supported(ledger):
    data = snapshot(execution(quantity="1e1", price="2.5E+1"))
    assert ingest_stock_observations(ledger, data, account="DU1") == 1
    assert ledger.snapshot("DU1", NOW)["filled_micros"] == 250_000_000
