from datetime import UTC, datetime
import asyncio
import os
import select
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from ib_async import Contract, Order

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.db import database, initialize_database
from app.models.trading import OrderPreviewRequest, OrderSubmissionResponse
from app.services import execution_guard
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingRuntime, TradingService


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / 'guard.sqlite')
    initialize_database(path)
    yield path
    if not database.is_closed():
        database.close()


def test_actual_process_crash_leaves_guard_and_blocks_another_process(db):
    source = '''
import sys, time
from app.db import initialize_database
from app.services.execution_guard import hold
initialize_database(sys.argv[1])
with hold("child"):
    print("held", flush=True)
    time.sleep(60)
'''
    env = dict(os.environ, PYTHONPATH=str(Path.cwd()))
    proc = subprocess.Popen([sys.executable, '-c', source, db], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env)
    try:
        assert select.select([proc.stdout], [], [], 10)[0], 'Child failed to acquire guard within 10 seconds'
        assert proc.stdout.readline().strip() == 'held'
        with pytest.raises(TradingValidationError, match='liveness lock'):
            with execution_guard.hold('parent'):
                pass
        proc.kill()
        proc.wait(timeout=5)
        with pytest.raises(TradingValidationError, match='unresolved guard'):
            with execution_guard.hold('after-crash'):
                pass
        assert database.execute_sql('SELECT operation FROM execution_guard').fetchone()[0] == 'child'
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()


def test_guard_releases_after_failure_and_rejects_nesting(db):
    with pytest.raises(ValueError):
        with execution_guard.hold('test'):
            execution_guard.assert_owned()
            with pytest.raises(TradingValidationError, match='Nested'):
                with execution_guard.hold('nested'):
                    pass
            raise ValueError('failed')
    with execution_guard.hold('next'):
        execution_guard.assert_owned()


def test_changed_database_identity_fails_closed_and_keeps_guard(db, monkeypatch):
    identity = execution_guard._database_identity()
    with pytest.raises(TradingValidationError, match='database changed'):
        with execution_guard.hold('test'):
            monkeypatch.setattr(execution_guard, '_database_identity', lambda: (identity[0], (0, 0)))
            execution_guard.assert_owned()
    assert database.execute_sql('SELECT count(*) FROM execution_guard').fetchone()[0] == 1


def test_broker_side_effect_requires_current_guard(db):
    client = IBGatewayClient(Settings(env='test'))
    client._paper_order_binding = lambda: (1, 'DU123')
    sent = []
    client._ib = SimpleNamespace(placeOrder=lambda contract, order: sent.append(order))
    with pytest.raises(TradingValidationError, match='guard is required'):
        client._place_bound_paper_order(Contract(conId=123), Order(orderType='LMT'), (1, 'DU123'))
    assert sent == []
    with execution_guard.hold('order'):
        client._place_bound_paper_order(Contract(conId=123), Order(orderType='LMT'), (1, 'DU123'))
    assert len(sent) == 1


async def test_independent_service_runtimes_cannot_check_risk_concurrently(db):
    first = TradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    second = TradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    first._runtime, second._runtime = TradingRuntime(), TradingRuntime()
    entered, release = asyncio.Event(), asyncio.Event()
    checked = []
    async def binding(): return (1, 'DU123')
    async def risk(request, *, expected_account):
        checked.append(request.client_request_id)
        if request.client_request_id == 'first':
            entered.set()
            await release.wait()
        return SimpleNamespace(policy_decision='allowed', con_id=123, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC))
    async def submit(request, binding, *_args, **_kwargs):
        return OrderSubmissionResponse(order_id='1', status='Submitted', symbol='ABC', action='BUY', quantity=1,
                                       order_type='LMT', time_in_force='DAY', broker_account=binding[1], client_request_id=request.client_request_id)
    async def audit(*args): pass
    for service in (first, second):
        service._capture_paper_order_binding = binding
        service.get_execution_guardrails = risk
        service._submit_normalized_order = submit
        service._write_audit_event = audit
        service._record_order_lifecycle_from_submission = lambda *_: None
    def req(key):
        return OrderPreviewRequest(symbol='ABC', action='BUY', quantity=1, order_type='LMT', limit_price=10, client_request_id=key)
    task = asyncio.create_task(first.submit_order(req('first')))
    await entered.wait()
    with pytest.raises(TradingValidationError, match='liveness lock'):
        await second.submit_order(req('second'))
    assert checked == ['first']
    release.set()
    await task
    await second.submit_order(req('second'))
    assert checked == ['first', 'second']


async def test_cancelled_operation_releases_guard_when_process_is_alive(db):
    entered = asyncio.Event()
    async def operation():
        with execution_guard.hold('cancel-test'):
            entered.set()
            await asyncio.Event().wait()
    task = asyncio.create_task(operation())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with execution_guard.hold('next'):
        execution_guard.assert_owned()


def test_lost_guard_cannot_reach_broker(db):
    client = IBGatewayClient(Settings(env='test'))
    client._paper_order_binding = lambda: (1, 'DU123')
    sent = []
    client._ib = SimpleNamespace(placeOrder=lambda contract, order: sent.append(order))
    with pytest.raises(TradingValidationError, match='ownership was lost'):
        with execution_guard.hold('order'):
            database.execute_sql('DELETE FROM execution_guard')
            client._place_bound_paper_order(Contract(conId=123), Order(orderType='LMT'), (1, 'DU123'))
    assert sent == []


def test_successful_return_after_possible_effect_keeps_guard_if_intent_unresolved(db):
    from app.services import submission_journal
    request = OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='LMT',
                                  limit_price=10, client_request_id='unresolved-guard')
    with execution_guard.hold('order'):
        submission_journal.begin('order', request, account='DU123')
        execution_guard.mark_effect_possible()
    status = execution_guard.status()
    assert status['held'] and status['phase'] == 'effect_possible' and status['unresolved_intents'] == 1
    with pytest.raises(TradingValidationError, match='unresolved guard'):
        with execution_guard.hold('next'):
            pass
    with pytest.raises(TradingValidationError, match='cannot be proven safe'):
        execution_guard.recover_pre_effect(status['guard_id'], 'operator')


@pytest.fixture(autouse=True)
def isolate_other_controls_from_temporary_account_gate(monkeypatch):
    """Exercise existing controls independently; the real gate has dedicated tests."""
    from app.services.risk import account_value_execution_gate
    monkeypatch.setattr(account_value_execution_gate, "require_verified_account_values", lambda: None)


def test_guard_storage_failure_never_enters_execution_scope(db, monkeypatch):
    import sqlite3

    original_execute_sql = database.execute_sql
    entered = False

    def fail_guard_insert(sql, *args, **kwargs):
        if "INSERT INTO execution_guard" in sql:
            raise sqlite3.OperationalError("disk I/O error")
        return original_execute_sql(sql, *args, **kwargs)

    monkeypatch.setattr(database, "execute_sql", fail_guard_insert)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        with execution_guard.hold("storage-failure"):
            entered = True

    assert not entered
    monkeypatch.setattr(database, "execute_sql", original_execute_sql)
    assert original_execute_sql(
        "SELECT COUNT(*) FROM execution_guard WHERE slot = 1"
    ).fetchone()[0] == 0
    with pytest.raises(TradingValidationError, match="durable execution guard"):
        execution_guard.assert_owned()
