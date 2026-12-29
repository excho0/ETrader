import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from peewee import IntegrityError

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.core.instrument_types import InstrumentType
from app.db import ApprovalMandateStore, AuditEventRecord, database, initialize_database
from app.models.trading import ApprovalDecisionRequest, ApprovalMandateRequest, OrderPreviewRequest
from app.services.trading import ApprovalMandate, TradingRuntime, TradingService


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / 'approval.sqlite')
    initialize_database(path)
    yield path
    if not database.is_closed():
        database.close()


def mandate(status='approved', max_uses=1):
    now = datetime.now(UTC)
    return ApprovalMandate(mandate_id='m-1', status=status, created_at=now, expires_at=now + timedelta(hours=1),
        instrument_type=InstrumentType.STOCK, target_mode='paper', symbols=['ABC'], actions=['BUY'],
        max_order_notional=1000, max_uses=max_uses, uses_consumed=0,
        request_context={'risk_account': 'DU123', 'risk_currency': 'USD', 'contract_ids': [123]})


def service():
    s = TradingService(Settings(env='test', ib_target_mode='paper'))
    s._runtime = TradingRuntime()
    s._client = SimpleNamespace(connected_mode='paper')
    async def audit(*args): pass
    s._write_audit_event = audit
    return s


def request():
    return OrderPreviewRequest(symbol='ABC', action='BUY', quantity=1, order_type='LMT', limit_price=10)


def guards():
    return SimpleNamespace(estimated_notional_base=10, account='DU123', base_currency='USD', con_id=123,
                           policy_decision='allowed_with_approval')


@pytest.mark.parametrize('maximum', [1, 3])
def test_independent_connections_cannot_exceed_approval_uses(db, maximum):
    TradingService._persist_approval_mandate(mandate(max_uses=maximum))
    barrier = threading.Barrier(8)
    def worker():
        s = service()
        barrier.wait()
        try:
            return asyncio.run(s._consume_matching_approval_mandate(request(), guards())) is not None
        finally:
            if not database.is_closed():
                database.close()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: worker(), range(8)))
    row = ApprovalMandateStore.get_by_id('m-1')
    assert sum(results) == maximum and row.status == 'consumed' and int(row.uses_consumed) == maximum
    assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'approval_mandate_consumed').count() == maximum


async def test_stale_process_cannot_resurrect_revoked_or_consumed_mandate(db):
    TradingService._persist_approval_mandate(mandate(status='pending'))
    first, stale = service(), service()
    stale._load_persistent_state()
    await first.approve_mandate('m-1', ApprovalDecisionRequest(actor='operator'))
    assert await first._consume_matching_approval_mandate(request(), guards()) is not None
    with pytest.raises(TradingValidationError, match='not pending'):
        await stale.approve_mandate('m-1', ApprovalDecisionRequest(actor='other'))
    assert await stale._consume_matching_approval_mandate(request(), guards()) is None
    assert ApprovalMandateStore.get_by_id('m-1').status == 'consumed'


async def test_revoked_mandate_cannot_be_consumed_from_stale_cache(db):
    TradingService._persist_approval_mandate(mandate())
    first, stale = service(), service()
    stale._load_persistent_state()
    await first.revoke_mandate('m-1', ApprovalDecisionRequest(actor='operator'))
    assert await stale._consume_matching_approval_mandate(request(), guards()) is None
    assert ApprovalMandateStore.get_by_id('m-1').status == 'revoked'


async def test_corrupt_scope_is_not_treated_as_wildcard(db):
    TradingService._persist_approval_mandate(mandate())
    ApprovalMandateStore.update(symbols_json='invalid').where(ApprovalMandateStore.mandate_id == 'm-1').execute()
    assert await service()._consume_matching_approval_mandate(request(), guards()) is None


async def test_storage_failure_does_not_return_a_consumed_approval(db, monkeypatch):
    TradingService._persist_approval_mandate(mandate())
    s = service()
    def fail(_): raise OSError('storage failed')
    monkeypatch.setattr(s, '_persist_approval_mandate', fail)
    with pytest.raises(OSError, match='storage failed'):
        await s._consume_matching_approval_mandate(request(), guards())
    row = ApprovalMandateStore.get_by_id('m-1')
    assert row.status == 'approved' and int(row.uses_consumed) == 0


def test_revoke_and_consume_are_serialized_across_connections(db):
    TradingService._persist_approval_mandate(mandate())
    barrier = threading.Barrier(2)
    def worker(operation):
        s = service()
        barrier.wait()
        try:
            if operation == 'consume':
                return asyncio.run(s._consume_matching_approval_mandate(request(), guards())) is not None
            try:
                asyncio.run(s.revoke_mandate('m-1', ApprovalDecisionRequest(actor='operator')))
                return True
            except TradingValidationError:
                return False
        finally:
            if not database.is_closed():
                database.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        consumed, revoked = list(pool.map(worker, ('consume', 'revoke')))
    row = ApprovalMandateStore.get_by_id('m-1')
    assert consumed != revoked
    assert row.status == ('consumed' if consumed else 'revoked')
    database.close()
    initialize_database(db)
    assert ApprovalMandateStore.get_by_id('m-1').status == row.status


@pytest.mark.parametrize('change', ['disconnect', 'reconnect', 'mutated_accounts'])
async def test_mandate_creation_rejects_session_change_during_final_account_read(db, change):
    service = TradingService(Settings(env='test', ib_target_mode='paper'))
    shared = ['DU123']
    client = SimpleNamespace(connected_mode='paper', _session_generation=1, connected=True)
    calls = 0
    async def ensure(): pass
    async def accounts():
        nonlocal calls
        calls += 1
        if calls == 2:
            if change == 'disconnect':
                client.connected = False
            if change == 'reconnect':
                client._session_generation += 1
            if change == 'mutated_accounts':
                shared[:] = ['DU999']
        return shared
    async def risk(): return SimpleNamespace(account='DU123', base_currency='USD')
    client.ensure_connected = ensure
    client.managed_accounts = accounts
    client.is_connected = lambda: client.connected
    service._client = client
    service.get_account_risk_snapshot = risk
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.create_approval_mandate(ApprovalMandateRequest(max_order_notional=100, contract_ids=[123], target_mode='paper'))
    assert ApprovalMandateStore.select().count() == 0


def fail_audit_in_database():
    database.execute_sql("""CREATE TRIGGER fail_approval_audit BEFORE INSERT ON audit_event_record
        BEGIN SELECT RAISE(ABORT, 'audit storage unavailable'); END""")


@pytest.mark.parametrize(('operation', 'initial'), [
    ('approve', 'pending'), ('reject', 'pending'), ('revoke', 'approved'), ('consume', 'approved'),
])
async def test_mandate_transition_rolls_back_if_audit_insert_fails(db, operation, initial):
    TradingService._persist_approval_mandate(mandate(status=initial))
    s = service()
    s._load_persistent_state()
    fail_audit_in_database()
    with pytest.raises(IntegrityError, match='audit storage unavailable'):
        if operation == 'consume':
            await s._consume_matching_approval_mandate(request(), guards())
        else:
            await getattr(s, f'{operation}_mandate')('m-1', ApprovalDecisionRequest(actor='operator'))
    row = ApprovalMandateStore.get_by_id('m-1')
    assert row.status == initial and int(row.uses_consumed) == 0
    assert s._runtime.approval_mandates['m-1'].status == initial
    assert AuditEventRecord.select().count() == 0


async def test_creation_rolls_back_if_audit_insert_fails(db):
    s = service()
    async def ensure(): pass
    async def accounts(): return ['DU123']
    async def risk(): return SimpleNamespace(account='DU123', base_currency='USD')
    s._client = SimpleNamespace(connected_mode='paper', _session_generation=1,
        ensure_connected=ensure, managed_accounts=accounts, is_connected=lambda: True)
    s.get_account_risk_snapshot = risk
    fail_audit_in_database()
    with pytest.raises(IntegrityError, match='audit storage unavailable'):
        await s.create_approval_mandate(ApprovalMandateRequest(max_order_notional=100, contract_ids=[123]))
    assert ApprovalMandateStore.select().count() == 0
    assert AuditEventRecord.select().count() == 0
    assert not s._runtime.approval_mandates


async def test_approval_and_audit_commit_together(db):
    TradingService._persist_approval_mandate(mandate(status='pending'))
    s = service()
    result = await s.approve_mandate('m-1', ApprovalDecisionRequest(actor='operator', note='reviewed'))
    assert result.status == 'approved' and ApprovalMandateStore.get_by_id('m-1').status == 'approved'
    event = AuditEventRecord.get(AuditEventRecord.event_type == 'approval_mandate_approved')
    assert event.approval_id == 'm-1' and event.actor == 'operator'


async def test_journal_failure_rolls_back_approval_consumption(db, monkeypatch):
    from app.services import submission_journal
    TradingService._persist_approval_mandate(mandate())
    s = service()
    def fail(*args, **kwargs):
        raise OSError("journal unavailable")
    monkeypatch.setattr(submission_journal, "begin", fail)
    payload = request().model_copy(update={"client_request_id": "atomic-1"})
    with pytest.raises(OSError, match="journal unavailable"):
        await s._consume_matching_approval_mandate(payload, guards(), journal_operation="order",
                                                   journal_request=payload, account="DU123")
    row = ApprovalMandateStore.get_by_id("m-1")
    assert row.status == "approved" and int(row.uses_consumed) == 0
    assert AuditEventRecord.select().count() == 0
