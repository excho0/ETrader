from datetime import UTC, datetime

import pytest

from app.models.trading import BrokerExecutionObservation, BrokerExecutionSnapshot
from app.services.risk.broker_intake import ingest_stock_observations
from app.services.risk.daily_ledger import DailyExposureLedger, LedgerError


NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


@pytest.fixture
def ledger(tmp_path):
    result = DailyExposureLedger(str(tmp_path / 'ledger.sqlite'))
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
    values = dict(account='DU1', observed_at=NOW, observed_count=len(rows), truncated=False, executions=list(rows))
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
                          (snapshot(execution(), observed_count=2), 'DU1'),
                          (snapshot(execution()), 'DU2')]:
        with pytest.raises(LedgerError):
            ingest_stock_observations(ledger, data, account=account)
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
                                       _session_generation=1, is_connected=lambda: True)
    observed = await service.get_broker_execution_snapshot()
    assert ingest_stock_observations(ledger, observed, account='DU1') == 1
    state = ledger.snapshot('DU1', NOW)
    assert state['filled_micros'] == 20_000_000
    assert not observed.history_complete and not state['reconciled'] and not state['authorizes_live_execution']
