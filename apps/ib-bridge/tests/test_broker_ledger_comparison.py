from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings
from app.models.trading import BrokerExecutionObservation, BrokerExecutionSnapshot
from app.services.risk.broker_intake import compare_stock_observations, ingest_stock_observations
from app.services.risk.daily_ledger import DailyExposureLedger, LedgerError
from app.services.trading import TradingService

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


def test_read_only_ledger_comparison_does_not_change_database_or_return_ids(tmp_path):
    path = tmp_path / 'ledger.sqlite'
    writable = DailyExposureLedger(str(path), broker_mode='paper')
    writable.configure('DU1', 'USD', 'America/New_York')
    ingest_stock_observations(writable, snapshot(execution('private-id.01')), account='DU1')
    before_bytes = path.read_bytes()
    before_stat = path.stat()

    readonly = DailyExposureLedger(str(path), broker_mode='paper', read_only=True)
    result = compare_stock_observations(readonly, snapshot(execution('private-id.01')), account='DU1')

    assert result['exact_evidence_count'] == 1
    assert path.read_bytes() == before_bytes
    assert path.stat().st_size == before_stat.st_size
    assert path.stat().st_mtime_ns == before_stat.st_mtime_ns
    with pytest.raises(LedgerError, match='read-only'):
        readonly.configure('DU1', 'USD', 'America/New_York')


def test_read_only_open_does_not_create_missing_ledger(tmp_path):
    path = tmp_path / 'missing.sqlite'
    with pytest.raises(LedgerError):
        DailyExposureLedger(str(path), broker_mode='paper', read_only=True)
    assert not path.exists()


@pytest.mark.asyncio
async def test_service_comparison_is_counts_only_and_never_authorizes(tmp_path):
    path = tmp_path / 'daily-exposure-paper.sqlite3'
    ledger = DailyExposureLedger(str(path), broker_mode='paper')
    ledger.configure('DU1', 'USD', 'America/New_York')
    ingest_stock_observations(ledger, snapshot(execution('private-id.01')), account='DU1')
    service = TradingService(Settings(env='test', data_dir=str(tmp_path)))
    service.get_broker_execution_snapshot = AsyncMock(return_value=snapshot(execution('private-id.01')))

    response = await service.get_broker_ledger_comparison(requested_account='DU1')
    public = response.model_dump()

    assert response.exact_evidence_count == 1
    assert response.history_complete is False
    assert response.reconciled is False
    assert response.authorizes_trading is False
    assert response.authorizes_live_execution is False
    assert 'private-id.01' not in str(public)
    assert 'account' not in public


@pytest.mark.asyncio
async def test_service_finds_unsuffixed_journal_reference(tmp_path):
    import hashlib
    import json

    from peewee import SqliteDatabase

    from app.db import SubmissionIntent
    from app.models.trading import OrderSubmissionResponse

    db = SqliteDatabase(':memory:')
    request = dict(client_request_id='r1', symbol='ABC', instrument_type='stock',
                   action='BUY', order_type='LMT', quantity=2, time_in_force='DAY')
    fingerprint = hashlib.sha256(json.dumps({'operation': 'order', 'request': request},
        sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    reference = 'ET' + hashlib.sha256(b'etrader-v1\0order\0r1').hexdigest()[:24]
    response = OrderSubmissionResponse(order_id='10', status='Submitted', symbol='ABC', action='BUY',
        quantity=2, order_type='LMT', time_in_force='DAY', client_request_id='r1',
        broker_account='DU1', broker_client_id=2, broker_perm_id=20, broker_contract_id=7)
    with db.bind_ctx([SubmissionIntent]):
        db.create_tables([SubmissionIntent])
        SubmissionIntent.create(request_id='r1', fingerprint=fingerprint, operation='order',
            account='DU1', request_json=json.dumps(request), broker_reference=reference,
            state='completed', response_json=response.model_dump_json())
        ledger = DailyExposureLedger(str(tmp_path / 'daily-exposure-paper.sqlite3'), broker_mode='paper')
        ledger.configure('DU1', 'USD', 'America/New_York')
        service = TradingService(Settings(env='test', data_dir=str(tmp_path)))
        observed = execution('private.01', order_reference=reference + '-0', client_id=2,
                             order_id=10, permanent_id=20)
        service.get_broker_execution_snapshot = AsyncMock(return_value=snapshot(observed))
        result = await service.get_broker_ledger_comparison('DU1')
        assert result.attributable_execution_count == 1
        assert not result.authorizes_trading


def test_http_broker_ledger_comparison_requires_read_access():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.routes.trading import router
    from app.core.config import get_settings
    from app.models.trading import BrokerLedgerComparisonResponse

    app = FastAPI()
    app.state.trading_service = SimpleNamespace(
        get_broker_ledger_comparison=AsyncMock(return_value=BrokerLedgerComparisonResponse(
            broker_mode='paper', broker_observed_at=NOW, compared_at=NOW,
            observed_count=0, local_total_count=0, exact_evidence_count=0,
            observed_not_recorded_count=0, conflicting_count=0, local_not_observed_count=0,
            samples_truncated=False,
        )),
    )
    app.include_router(router)
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, env='test', auth_enabled=True, auth_agent_token='read-only-test-token',
    )

    with TestClient(app) as http:
        assert http.get('/trading/orders/executions/ledger-comparison').status_code == 401
        response = http.get('/trading/orders/executions/ledger-comparison',
                            headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200
    assert response.json()['authorizes_live_execution'] is False


def test_comparison_uses_verified_request_attribution_without_mutation(ledger):
    from app.services.risk.broker_intake import _prepare_stock_observations
    from dataclasses import replace

    observed = snapshot(execution('linked.01'))
    fill = replace(_prepare_stock_observations(ledger, observed, account='DU1')[0], request_id='request-1')
    ledger.record_fills('DU1', [fill])
    before = ledger.snapshot('DU1', NOW)
    assert compare_stock_observations(ledger, observed, account='DU1')['conflicting_count'] == 1
    result = compare_stock_observations(ledger, observed, account='DU1', request_ids={'linked.01': 'request-1'})
    assert result['exact_evidence_count'] == 1 and not result['reconciled']
    assert ledger.snapshot('DU1', NOW) == before
    with pytest.raises(LedgerError, match='unobserved'):
        compare_stock_observations(ledger, observed, account='DU1', request_ids={'other': 'request-1'})


def test_correction_scan_overflow_rejects_comparison_and_write(ledger, monkeypatch):
    from app.services.risk import daily_ledger
    ingest_stock_observations(ledger, snapshot(execution('first.01'), execution('second.01')), account='DU1')
    monkeypatch.setattr(daily_ledger, '_MAX_CORRECTION_SCAN_ROWS', 1)
    with pytest.raises(LedgerError, match='scan limit'):
        compare_stock_observations(ledger, snapshot(execution('first.01')), account='DU1')
    with pytest.raises(LedgerError, match='scan limit'):
        ingest_stock_observations(ledger, snapshot(execution('third.01')), account='DU1')
    monkeypatch.setattr(daily_ledger, '_MAX_CORRECTION_SCAN_ROWS', 10)
    result = compare_stock_observations(ledger, snapshot(), account='DU1')
    assert result['local_total_count'] == 2


def test_correction_scan_limit_prevents_atomic_batch_from_exceeding_capacity(ledger, monkeypatch):
    from app.services.risk import daily_ledger
    monkeypatch.setattr(daily_ledger, '_MAX_CORRECTION_SCAN_ROWS', 1)
    with pytest.raises(LedgerError, match='scan limit'):
        ingest_stock_observations(ledger, snapshot(execution('first.01'), execution('second.01')), account='DU1')
    assert compare_stock_observations(ledger, snapshot(), account='DU1')['local_total_count'] == 0
