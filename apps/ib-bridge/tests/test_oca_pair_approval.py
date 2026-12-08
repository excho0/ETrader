import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from peewee import IntegrityError
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.db import ApprovalMandateStore, AuditEventRecord, database, initialize_database
from app.models.trading import (ApprovalDecisionRequest, ExecutionGuardrailsResponse, OcaPairApprovalRequest,
    OcaPairRiskPreviewResponse, OrderPreviewRequest, PositionExitOcaRequest)
from app.services.trading import TradingRuntime, TradingService


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / 'pair-approval.sqlite')
    initialize_database(path)
    yield path
    if not database.is_closed():
        database.close()


def order(**changes):
    data = dict(symbol='AAPL', quantity=2, take_profit_price=110, stop_loss_price=90, client_request_id='pair-1')
    data.update(changes)
    return PositionExitOcaRequest(**data)


def pair_preview(request, scenario='normal'):
    def leg(kind):
        return ExecutionGuardrailsResponse(symbol=request.symbol, con_id=123, account='DU123', base_currency='USD',
            action='SELL', quantity=request.quantity, order_type=kind, time_in_force='DAY', allowed=True,
            limit_price=(999 if scenario == 'leg_mismatch' else request.take_profit_price) if kind == 'LMT' else None,
            stop_price=request.stop_loss_price if kind == 'STP' else None,
            policy_decision='blocked' if scenario == 'leg_blocked' else 'allowed',
            approval_required=False, severity='ok', estimated_notional_base=220)
    return OcaPairRiskPreviewResponse(account='DU999' if scenario == 'account_mismatch' else 'DU123', con_id=123,
        observed_position=10, observed_open_sell_quantity=0, quantity_per_leg=request.quantity,
        both_legs_and_observed_sells_position=6, potential_short_quantity=0,
        combined_estimated_notional_base=440, estimate_base_currency='USD', combined_estimated_position_base=1100,
        estimated_pair_concentration_percent=.11, estimated_pair_gross_proxy_base=1540,
        pair_approval_may_be_required=True, partial_pair_policy_blockers=['blocked'] if scenario == 'blocked' else [],
        take_profit_guardrails=leg('LMT'), stop_loss_guardrails=leg('STP'),
        observed_at=datetime.now(UTC) - timedelta(seconds=60 if scenario == 'stale' else 0))


def service(scenario='normal'):
    svc = TradingService(Settings(env='test', ib_target_mode='paper'))
    svc._runtime = TradingRuntime()
    client = SimpleNamespace(connected_mode='paper', _session_generation=1, connected=True)
    async def ensure(): pass
    async def accounts(): return ['DU123']
    async def preview(request):
        if scenario == 'reconnect':
            client._session_generation += 1
        return pair_preview(request, scenario)
    client.ensure_connected = ensure
    client.managed_accounts = accounts
    client.is_connected = lambda: client.connected
    svc._client = client
    svc.preview_position_exit_oca = preview
    return svc


async def test_pair_mandate_is_exact_reviewable_and_cannot_approve_single_order(db):
    svc = service()
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    assert created.scope_kind == 'oca_pair' and created.status == 'pending' and created.max_uses == 1
    scope = created.oca_pair_scope
    assert scope and (scope.account, scope.con_id, scope.quantity) == ('DU123', 123, 2)
    assert (scope.take_profit_price, scope.stop_loss_price, scope.client_request_id) == (110, 90, 'pair-1')
    assert (scope.estimated_combined_notional_base, scope.estimated_position_base,
            scope.estimated_concentration_percent, scope.estimated_gross_proxy_base) == (440, 1100, .11, 1540)
    assert scope.authorizes_execution is False and 'not execution authorization' in scope.notice
    assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'oca_pair_approval_mandate_created').count() == 1
    approved = await svc.approve_mandate(created.mandate_id, ApprovalDecisionRequest(actor='operator'))
    assert approved.status == 'approved' and approved.oca_pair_scope == scope
    one_order = OrderPreviewRequest(symbol='AAPL', action='SELL', quantity=2, order_type='LMT', limit_price=110)
    guard = SimpleNamespace(estimated_notional_base=220, account='DU123', base_currency='USD', con_id=123,
                            policy_decision='allowed_with_approval')
    assert await svc._consume_matching_approval_mandate(one_order, guard) is None
    assert int(ApprovalMandateStore.get_by_id(created.mandate_id).uses_consumed) == 0
    with pytest.raises(TradingValidationError, match='OCA submission is blocked'):
        await svc._submit_position_exit_oca_locked(order())


@pytest.mark.parametrize('scenario', ['blocked', 'stale', 'account_mismatch', 'reconnect', 'leg_mismatch', 'leg_blocked'])
async def test_invalid_preview_or_session_never_creates_mandate(db, scenario):
    with pytest.raises(TradingValidationError):
        await service(scenario).create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    assert ApprovalMandateStore.select().count() == 0 and AuditEventRecord.select().count() == 0


@pytest.mark.parametrize('client_id', [None, '', ' padded '])
async def test_missing_or_ambiguous_request_id_is_rejected(db, client_id):
    with pytest.raises((TradingValidationError, ValidationError)):
        await service().create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order(client_request_id=client_id)))
    assert ApprovalMandateStore.select().count() == 0


async def test_corrupted_scope_cannot_be_approved_or_matched(db):
    svc = service()
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    row = ApprovalMandateStore.get_by_id(created.mandate_id)
    context = json.loads(row.request_context_json)
    context['oca_scope']['take_profit_price'] = 999
    ApprovalMandateStore.update(request_context_json=json.dumps(context)).where(
        ApprovalMandateStore.mandate_id == created.mandate_id).execute()
    with pytest.raises(TradingValidationError, match='data is invalid'):
        await svc.approve_mandate(created.mandate_id, ApprovalDecisionRequest(actor='operator'))
    assert ApprovalMandateStore.get_by_id(created.mandate_id).status == 'pending'


async def test_pair_creation_rolls_back_on_audit_failure(db):
    svc = service()
    database.execute_sql("""CREATE TRIGGER fail_pair_audit BEFORE INSERT ON audit_event_record
        BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END""")
    with pytest.raises(IntegrityError, match='audit unavailable'):
        await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    assert ApprovalMandateStore.select().count() == 0 and AuditEventRecord.select().count() == 0
    assert not svc._runtime.approval_mandates


def test_concurrent_duplicate_pair_requests_create_only_one_mandate(db):
    barrier = threading.Barrier(2)
    def worker():
        svc = service()
        barrier.wait()
        try:
            try:
                asyncio.run(svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order())))
                return True
            except TradingValidationError:
                return False
        finally:
            if not database.is_closed():
                database.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: worker(), range(2)))
    assert sum(results) == 1 and ApprovalMandateStore.select().count() == 1
    assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'oca_pair_approval_mandate_created').count() == 1


async def test_original_request_mutation_during_preview_does_not_change_scope(db):
    svc = service()
    entered, proceed = asyncio.Event(), asyncio.Event()
    async def preview(frozen_order):
        entered.set()
        await proceed.wait()
        return pair_preview(frozen_order)
    svc.preview_position_exit_oca = preview
    req = OcaPairApprovalRequest(order=order())
    task = asyncio.create_task(svc.create_oca_pair_approval_mandate(req))
    await entered.wait()
    req.order.quantity = 5
    req.order.take_profit_price = 999
    proceed.set()
    result = await task
    assert result.oca_pair_scope.quantity == 2 and result.oca_pair_scope.take_profit_price == 110


async def test_existing_submission_id_cannot_be_reused_for_pair_mandate(db):
    from app.services import submission_journal
    submission_journal.begin('oca', order(), account='DU123')
    with pytest.raises(TradingValidationError, match='already been used'):
        await service().create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    assert ApprovalMandateStore.select().count() == 0


async def test_revoked_pair_request_id_cannot_be_reused(db):
    svc = service()
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    await svc.revoke_mandate(created.mandate_id, ApprovalDecisionRequest(actor='operator'))
    with pytest.raises(TradingValidationError, match='already been used'):
        await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    assert ApprovalMandateStore.select().count() == 1


async def test_pair_scope_survives_database_restart(db):
    svc = service()
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    database.close()
    initialize_database(db)
    restored = await service().get_approval_mandate(created.mandate_id)
    assert restored.oca_pair_scope == created.oca_pair_scope and restored.max_uses == 1


def test_http_pair_creation_and_approval_require_distinct_scopes(db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = service
    app.dependency_overrides[get_settings] = lambda: Settings(env='test', auth_enabled=True,
        auth_agent_token='agent-test-token', auth_execute_token='execution-test-token')
    body = OcaPairApprovalRequest(order=order()).model_dump(mode='json')
    with TestClient(app) as http:
        assert http.post('/trading/positions/exit/oca/approval-mandate', json=body).status_code == 401
        created = http.post('/trading/positions/exit/oca/approval-mandate', json=body,
                            headers={'Authorization': 'Bearer agent-test-token'})
        assert created.status_code == 200 and created.json()['oca_pair_scope']['authorizes_execution'] is False
        path = '/trading/orders/approval-mandate/' + created.json()['mandate_id'] + '/approve'
        assert http.post(path, json={}, headers={'Authorization': 'Bearer agent-test-token'}).status_code == 403
        approved = http.post(path, json={'actor': 'operator'}, headers={'Authorization': 'Bearer execution-test-token'})
        assert approved.status_code == 200 and approved.json()['oca_pair_scope']['authorizes_execution'] is False


async def test_pair_approval_rolls_back_if_audit_fails(db):
    svc = service()
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    database.execute_sql("""CREATE TRIGGER fail_pair_approval_audit BEFORE INSERT ON audit_event_record
        BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END""")
    with pytest.raises(IntegrityError, match='audit unavailable'):
        await svc.approve_mandate(created.mandate_id, ApprovalDecisionRequest(actor='operator'))
    assert ApprovalMandateStore.get_by_id(created.mandate_id).status == 'pending'
    assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'approval_mandate_approved').count() == 0


async def test_pair_marker_corruption_never_becomes_single_order_approval(db):
    svc = service()
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    await svc.approve_mandate(created.mandate_id, ApprovalDecisionRequest(actor='operator'))
    row = ApprovalMandateStore.get_by_id(created.mandate_id)
    context = json.loads(row.request_context_json)
    context.pop('scope_kind')
    ApprovalMandateStore.update(request_context_json=json.dumps(context)).where(
        ApprovalMandateStore.mandate_id == created.mandate_id).execute()
    one_order = OrderPreviewRequest(symbol='AAPL', action='SELL', quantity=2, order_type='LMT', limit_price=110)
    guard = SimpleNamespace(estimated_notional_base=220, account='DU123', base_currency='USD', con_id=123,
                            policy_decision='allowed_with_approval')
    assert await svc._consume_matching_approval_mandate(one_order, guard) is None
    assert int(ApprovalMandateStore.get_by_id(created.mandate_id).uses_consumed) == 0
