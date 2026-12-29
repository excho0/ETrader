import fcntl
import os
import select
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.errors import TradingValidationError
from app.db import AuditEventRecord, database, initialize_database
from app.services import execution_guard, submission_journal
from app.models.trading import OrderPreviewRequest


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / 'recovery.sqlite')
    initialize_database(path)
    yield path
    if not database.is_closed():
        database.close()


def crash_guard(path, *, effect=False):
    source = '''
import sys, time
from app.db import initialize_database
from app.services.execution_guard import hold, mark_effect_possible
initialize_database(sys.argv[1])
with hold("child"):
    if sys.argv[2] == "effect": mark_effect_possible()
    print("held", flush=True)
    time.sleep(60)
'''
    env = dict(os.environ, PYTHONPATH=str(Path.cwd()))
    proc = subprocess.Popen([sys.executable, '-c', source, path, 'effect' if effect else 'pre'],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    try:
        assert select.select([proc.stdout], [], [], 10)[0]
        assert proc.stdout.readline().strip() == 'held'
    finally:
        proc.kill()
        proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()


def test_stopped_pre_effect_guard_can_be_recovered_with_audit(db):
    crash_guard(db)
    state = execution_guard.status()
    assert state['held'] and state['phase'] == 'pre_effect'
    token = database.execute_sql('SELECT token FROM execution_guard').fetchone()[0]
    assert token not in str(state) and state['guard_id'] != token
    execution_guard.recover_pre_effect(state['guard_id'], 'operator')
    assert not execution_guard.status()['held']
    events = list(AuditEventRecord.select().where(AuditEventRecord.event_type == 'execution_guard_recovered_pre_effect'))
    assert len(events) == 1 and events[0].actor == 'operator' and token not in events[0].payload_json
    with execution_guard.hold('next'):
        execution_guard.assert_owned()


def test_active_owner_and_changed_id_refuse_recovery(db):
    with execution_guard.hold('active'):
        state = execution_guard.status()
        with pytest.raises(TradingValidationError, match='liveness lock'):
            execution_guard.recover_pre_effect(state['guard_id'], 'operator')
    crash_guard(db)
    with pytest.raises(TradingValidationError, match='changed or is absent'):
        execution_guard.recover_pre_effect('0' * 24, 'operator')
    assert execution_guard.status()['held']


def test_effect_possible_or_unresolved_intent_never_auto_recovers(db):
    crash_guard(db, effect=True)
    state = execution_guard.status()
    assert state['phase'] == 'effect_possible'
    with pytest.raises(TradingValidationError, match='cannot be proven safe'):
        execution_guard.recover_pre_effect(state['guard_id'], 'operator')
    assert execution_guard.status()['held']


def test_unresolved_intent_blocks_pre_effect_recovery(db):
    req = OrderPreviewRequest(symbol='ABC', action='BUY', quantity=1, order_type='LMT', limit_price=1, client_request_id='pending')
    submission_journal.begin('order', req, account='DU123')
    crash_guard(db)
    state = execution_guard.status()
    assert state['unresolved_intents'] == 1
    with pytest.raises(TradingValidationError, match='Unresolved submission intents'):
        execution_guard.recover_pre_effect(state['guard_id'], 'operator')
    assert execution_guard.status()['held']


def test_audit_failure_rolls_back_guard_recovery(db, monkeypatch):
    crash_guard(db)
    state = execution_guard.status()
    def fail(*args, **kwargs): raise OSError('audit storage failed')
    monkeypatch.setattr(AuditEventRecord, 'insert', fail)
    with pytest.raises(OSError, match='audit storage failed'):
        execution_guard.recover_pre_effect(state['guard_id'], 'operator')
    assert execution_guard.status()['held']


def test_legacy_unknown_phase_cannot_be_recovered(db):
    path, _ = execution_guard._database_identity()
    fd, identity = execution_guard._open_liveness_lock(path, create=True)
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
    database.execute_sql("INSERT INTO execution_guard(slot,token,operation,created_at,phase,lock_device,lock_inode) VALUES(1,?,?,?,'unknown',?,?)",
                         ('legacy-token', 'unknown', '2026-01-01', str(identity[0]), str(identity[1])))
    state = execution_guard.status()
    with pytest.raises(TradingValidationError, match='cannot be proven safe'):
        execution_guard.recover_pre_effect(state['guard_id'], 'operator')
    assert execution_guard.status()['held']


def test_upgrade_preserves_legacy_guard_and_old_inserts_fail_closed(tmp_path):
    import sqlite3
    from peewee import IntegrityError
    path = str(tmp_path / 'legacy.sqlite')
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE execution_guard (slot INTEGER PRIMARY KEY, token TEXT NOT NULL, operation TEXT NOT NULL, created_at TEXT NOT NULL)')
        connection.execute("INSERT INTO execution_guard VALUES (1, 'old-token', 'old-order', '2026-01-01')")
    initialize_database(path)
    try:
        assert execution_guard.status()['phase'] == 'unknown'
        database.execute_sql('DELETE FROM execution_guard')
        with pytest.raises(IntegrityError):
            database.execute_sql("INSERT INTO execution_guard (slot, token, operation, created_at) VALUES (1, 'old-token', 'old-order', '2026-01-01')")
        assert not execution_guard.status()['held']
    finally:
        database.close()


def test_exception_after_possible_side_effect_keeps_guard(db):
    with pytest.raises(ValueError):
        with execution_guard.hold('cancel'):
            execution_guard.mark_effect_possible()
            raise ValueError('cancel outcome unknown')
    state = execution_guard.status()
    assert state['held'] and state['phase'] == 'effect_possible'
    with pytest.raises(TradingValidationError, match='cannot be proven safe'):
        execution_guard.recover_pre_effect(state['guard_id'], 'operator')


def test_concurrent_recovery_has_exactly_one_winner(db):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    crash_guard(db)
    guard_id = execution_guard.status()['guard_id']
    barrier = threading.Barrier(6)
    def recover(_):
        barrier.wait()
        try:
            execution_guard.recover_pre_effect(guard_id, 'operator')
            return True
        except TradingValidationError:
            return False
        finally:
            if not database.is_closed():
                database.close()
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(recover, range(6)))
    assert sum(results) == 1 and not execution_guard.status()['held']
    assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'execution_guard_recovered_pre_effect').count() == 1


def test_replaced_liveness_file_blocks_guard_and_recovery(db):
    path, _ = execution_guard._database_identity()
    with pytest.raises(TradingValidationError, match='liveness lock identity changed'):
        with execution_guard.hold('owner'):
            os.unlink(path + '.execution.lock')
            fd = os.open(path + '.execution.lock', os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            state = execution_guard.status()
            with pytest.raises(TradingValidationError, match='cannot be proven safe'):
                execution_guard.recover_pre_effect(state['guard_id'], 'operator')
            execution_guard.assert_owned()
    assert execution_guard.status()['held']


def test_post_broker_exception_retains_effect_guard(db):
    from ib_async import Contract, Order
    from app.core.config import Settings
    from app.services.ib_client import IBGatewayClient
    from types import SimpleNamespace
    client = IBGatewayClient(Settings(env='test'))
    client._paper_order_binding = lambda: (1, 'DU123')
    def fail(*args): raise ConnectionError('unknown result')
    client._ib = SimpleNamespace(placeOrder=fail)
    with pytest.raises(ConnectionError):
        with execution_guard.hold('order'):
            client._place_bound_paper_order(Contract(conId=123), Order(orderType='LMT'), (1, 'DU123'))
    assert execution_guard.status()['phase'] == 'effect_possible'


def test_guard_http_scopes_and_input_validation(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes.trading import router
    from app.core.config import Settings, get_settings
    settings = Settings(env='test', auto_connect_on_startup=False, auth_enabled=True,
                        auth_agent_token='agent-token', auth_execute_token='execute-token',
                        database_path_paper=str(tmp_path / 'http.sqlite'), data_dir=str(tmp_path))
    initialize_database(settings.database_path_paper)
    crash_guard(settings.database_path_paper)
    guard_id = execution_guard.status()['guard_id']
    app = FastAPI()
    app.include_router(router, prefix='/api/v1')
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as client:
        url = '/api/v1/trading/execution-guard'
        assert client.get(url).status_code == 401
        assert client.get(url, headers={'Authorization': 'Bearer agent-token'}).status_code == 200
        recovery = url + '/recover-pre-effect'
        payload = {'guard_id': '0' * 24, 'actor': 'operator'}
        assert client.post(recovery, json=payload, headers={'Authorization': 'Bearer agent-token'}).status_code == 403
        assert client.post(recovery, json={'guard_id': 'bad', 'actor': 'operator'},
                           headers={'Authorization': 'Bearer execute-token'}).status_code == 422
        response = client.post(recovery, json={'guard_id': guard_id, 'actor': 'operator'},
                               headers={'Authorization': 'Bearer execute-token'})
        assert response.status_code == 200 and not response.json()['held']
        assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'execution_guard_recovered_pre_effect').count() == 1
    if not database.is_closed():
        database.close()


@pytest.fixture(autouse=True)
def allow_isolated_fake_broker_boundary(monkeypatch):
    # These tests exercise downstream mechanics with fake brokers only.
    from app.services.risk import account_value_execution_gate
    monkeypatch.setattr(account_value_execution_gate, "require_verified_account_values", lambda: None)
