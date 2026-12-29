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


async def approved_intent_service():
    svc = service()
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    await svc.approve_mandate(created.mandate_id, ApprovalDecisionRequest(actor='operator'))
    svc._settings.allow_paper_orders = True
    svc._settings.ib_read_only = False
    svc._client._paper_order_binding = lambda: (svc._client._session_generation, 'DU123')
    return svc, created


async def submission_ready_service(mandate_id):
    from eventkit import Event
    svc = service()
    svc._settings.allow_paper_orders = True
    svc._settings.ib_read_only = False
    svc._capture_paper_order_binding = lambda: asyncio.sleep(0, result=(1, 'DU123'))
    svc._assert_live_order_submission_allowed = lambda: None
    async def exposure(**_):
        return SimpleNamespace(con_id=123, current_position=10, open_sell_quantity=0)
    svc.get_symbol_exposure = exposure
    svc._client.ib = SimpleNamespace(orderStatusEvent=Event())
    svc._client._paper_order_binding = lambda: (1, 'DU123')
    return svc, order(approval_mandate_id=mandate_id)


async def test_pair_intent_requires_owned_guard_and_commits_three_records(db):
    from app.db import SubmissionIntent
    from app.services import execution_guard
    svc, created = await approved_intent_service()
    assert created.oca_pair_scope.scope_version == 2 and created.oca_pair_scope.order_fingerprint
    with pytest.raises(TradingValidationError, match='durable execution guard'):
        await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
    assert SubmissionIntent.select().count() == 0
    with execution_guard.hold('test_oca_intent'):
        assert await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123')) is None
    row = ApprovalMandateStore.get_by_id(created.mandate_id)
    assert row.status == 'consumed' and int(row.uses_consumed) == 1
    intent = SubmissionIntent.get_by_id('pair-1')
    assert intent.operation == 'oca' and intent.state == 'pending' and intent.account == 'DU123'
    assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'oca_pair_approval_mandate_consumed').count() == 1


async def test_pair_send_boundary_requires_matching_prepared_scope(db):
    from app.services import execution_guard, oca_safety, submission_journal
    svc, created = await approved_intent_service()
    reference = submission_journal.broker_reference('oca', order())
    with execution_guard.hold('test_oca_boundary'):
        await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
        with pytest.raises(TradingValidationError, match='blocked'):
            oca_safety.require_verified_oca_controls(reference, (1, 'DU123'))
        with oca_safety.prepared_oca_submission(order(), account='DU123', binding=(1, 'DU123'), contract_id=123):
            oca_safety.require_verified_oca_controls(reference, (1, 'DU123'))
            oca_safety.require_verified_oca_controls(f'{reference}-0', (1, 'DU123'))
            with pytest.raises(TradingValidationError, match='does not match'):
                oca_safety.require_verified_oca_controls(f'{reference}-0', (2, 'DU123'))
            with pytest.raises(TradingValidationError, match='does not match'):
                oca_safety.require_verified_oca_controls('other-0', (1, 'DU123'))
        with pytest.raises(TradingValidationError, match='blocked'):
            oca_safety.require_verified_oca_controls(reference, (1, 'DU123'))


async def test_partial_pair_send_stays_unresolved_and_blocks_retry(db, monkeypatch):
    from app.db import SubmissionIntent
    from app.services import execution_guard, oca_leg_journal, oca_safety, submission_journal
    from app.services.risk import account_value_execution_gate
    svc = service()
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    await svc.approve_mandate(created.mandate_id, ApprovalDecisionRequest(actor='operator'))
    svc, request = await submission_ready_service(created.mandate_id)
    monkeypatch.setattr(account_value_execution_gate, 'require_verified_account_values', lambda: None)
    async def send_one_then_lose_connection(**kwargs):
        oca_safety.require_verified_oca_controls(kwargs['broker_reference'], kwargs['expected_binding'])
        reference = kwargs['broker_reference']
        oca_leg_journal.mark_attempted_reference(f'{reference}-0', account='DU123')
        raise RuntimeError('simulated second-leg outcome uncertainty')
    svc._client.place_position_exit_oca = send_one_then_lose_connection
    with pytest.raises(TradingValidationError, match='outcome is unresolved'):
        await svc.submit_position_exit_oca(request)
    unresolved = submission_journal.unresolved()
    assert len(unresolved.intents) == 1
    assert [(leg.leg_index, leg.state) for leg in unresolved.intents[0].oca_legs] == [(0, 'attempted'), (1, 'planned')]
    assert SubmissionIntent.get_by_id('pair-1').state == 'pending'
    assert execution_guard.status()['unresolved_intents'] == 1


async def test_pair_failure_before_first_leg_is_durable_not_sent(db, monkeypatch):
    from app.db import SubmissionIntent
    from app.services import execution_guard, oca_safety
    from app.services.risk import account_value_execution_gate
    svc = service()
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order()))
    await svc.approve_mandate(created.mandate_id, ApprovalDecisionRequest(actor='operator'))
    svc, request = await submission_ready_service(created.mandate_id)
    monkeypatch.setattr(account_value_execution_gate, 'require_verified_account_values', lambda: None)
    async def fail_before_first_leg(**kwargs):
        oca_safety.require_verified_oca_controls(kwargs['broker_reference'], kwargs['expected_binding'])
        raise RuntimeError('simulated qualification failure')
    svc._client.place_position_exit_oca = fail_before_first_leg
    with pytest.raises(TradingValidationError, match='before either leg was sent'):
        await svc.submit_position_exit_oca(request)
    assert SubmissionIntent.get_by_id('pair-1').state == 'not_sent'
    assert execution_guard.status()['held'] is False
    assert execution_guard.status()['unresolved_intents'] == 0
def test_approval_mandate_is_not_part_of_order_identity():
    from app.services import submission_journal
    first = order()
    approved = order(approval_mandate_id='mandate-123')
    assert 'approval_mandate_id' not in approved.model_dump()
    assert submission_journal._identity('oca', first) == submission_journal._identity('oca', approved)


@pytest.mark.parametrize('changes', [
    {'quantity': 3}, {'take_profit_price': 111}, {'stop_loss_price': 89}, {'time_in_force': 'GTC'},
    {'exchange': 'NYSE'}, {'requester': 'other'}, {'agent_id': 'other'}, {'run_id': 'other'},
])
async def test_pair_intent_rejects_any_changed_request_without_consumption(db, changes):
    from app.db import SubmissionIntent
    from app.services import execution_guard
    svc, created = await approved_intent_service()
    with execution_guard.hold('test_oca_intent'):
        with pytest.raises(TradingValidationError, match='complete approved pair scope'):
            await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(**changes), binding=(1, 'DU123'))
    assert ApprovalMandateStore.get_by_id(created.mandate_id).status == 'approved'
    assert SubmissionIntent.select().count() == 0


@pytest.mark.parametrize(('field', 'value'), [
    ('combined_estimated_notional_base', 441), ('combined_estimated_position_base', 1101),
    ('estimated_pair_concentration_percent', .12), ('estimated_pair_gross_proxy_base', 1541),
    ('estimated_pair_gross_proxy_base', float('nan')),
])
async def test_pair_intent_rejects_increased_or_invalid_risk(db, field, value):
    from app.db import SubmissionIntent
    from app.services import execution_guard
    svc, created = await approved_intent_service()
    async def preview(req): return pair_preview(req).model_copy(update={field: value})
    svc.preview_position_exit_oca = preview
    with execution_guard.hold('test_oca_intent'):
        with pytest.raises(TradingValidationError):
            await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
    assert ApprovalMandateStore.get_by_id(created.mandate_id).status == 'approved'
    assert SubmissionIntent.select().count() == 0


@pytest.mark.parametrize('target', ['audit_event_record', 'submission_intent'])
async def test_pair_intent_rolls_back_mandate_audit_and_intent_on_database_failure(db, target):
    from app.db import SubmissionIntent
    from app.services import execution_guard
    svc, created = await approved_intent_service()
    database.execute_sql(f"CREATE TRIGGER fail_pair_intent BEFORE INSERT ON {target} "
                         "BEGIN SELECT RAISE(ABORT, 'intent storage unavailable'); END")
    with execution_guard.hold('test_oca_intent'):
        with pytest.raises(IntegrityError, match='intent storage unavailable'):
            await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
    assert ApprovalMandateStore.get_by_id(created.mandate_id).status == 'approved'
    assert SubmissionIntent.select().count() == 0
    assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'oca_pair_approval_mandate_consumed').count() == 0


async def test_completed_pair_intent_replays_without_new_preview_or_consumption(db):
    from app.models.trading import OrderSubmissionResponse
    from app.services import execution_guard, submission_journal
    svc, created = await approved_intent_service()
    with execution_guard.hold('test_oca_intent'):
        await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
    response = OrderSubmissionResponse(order_id='example', status='Submitted', symbol='AAPL', action='SELL',
        quantity=2, order_type='OCA', time_in_force='DAY', client_request_id='pair-1', broker_account='DU123')
    submission_journal.complete('oca', order(), response)
    async def unexpected_preview(_): pytest.fail('completed replay must not request another preview')
    svc.preview_position_exit_oca = unexpected_preview
    with execution_guard.hold('test_oca_replay'):
        replay = await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
    assert replay.idempotent_replay is True
    assert int(ApprovalMandateStore.get_by_id(created.mandate_id).uses_consumed) == 1
    assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'oca_pair_approval_mandate_consumed').count() == 1


async def test_legacy_pair_scope_remains_readable_but_cannot_prepare_intent(db):
    from app.models.trading import OcaPairApprovalScope
    from app.services import execution_guard
    from app.services.oca_approval_scope import fingerprint
    svc, created = await approved_intent_service()
    row = ApprovalMandateStore.get_by_id(created.mandate_id)
    context = json.loads(row.request_context_json)
    raw = context['oca_scope']
    raw.pop('scope_version')
    raw.pop('order_fingerprint')
    legacy = OcaPairApprovalScope.model_validate(raw)
    raw['fingerprint'] = fingerprint(legacy)
    ApprovalMandateStore.update(request_context_json=json.dumps(context)).where(
        ApprovalMandateStore.mandate_id == created.mandate_id).execute()
    restored = await svc.get_approval_mandate(created.mandate_id)
    assert restored.oca_pair_scope.scope_version == 1
    with execution_guard.hold('test_legacy_scope'):
        with pytest.raises(TradingValidationError, match='complete approved pair scope'):
            await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))


@pytest.mark.parametrize('scenario', ['stale', 'blocked', 'reconnect'])
async def test_pair_intent_rechecks_risk_and_binding_without_consumption(db, scenario):
    from app.db import SubmissionIntent
    from app.services import execution_guard
    svc, created = await approved_intent_service()
    async def changed_preview(req):
        if scenario == 'reconnect':
            svc._client._session_generation += 1
        return pair_preview(req, scenario)
    svc.preview_position_exit_oca = changed_preview
    with execution_guard.hold('test_oca_intent'):
        with pytest.raises(TradingValidationError):
            await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
    assert ApprovalMandateStore.get_by_id(created.mandate_id).status == 'approved'
    assert SubmissionIntent.select().count() == 0


async def test_revoked_pair_mandate_cannot_create_intent(db):
    from app.db import SubmissionIntent
    from app.services import execution_guard
    svc, created = await approved_intent_service()
    await svc.revoke_mandate(created.mandate_id, ApprovalDecisionRequest(actor='operator'))
    with execution_guard.hold('test_revoked_oca'):
        with pytest.raises(TradingValidationError, match='approved pair mandate'):
            await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
    assert SubmissionIntent.select().count() == 0
    assert ApprovalMandateStore.get_by_id(created.mandate_id).status == 'revoked'


def test_pair_intent_database_transaction_allows_one_concurrent_consumption(db, monkeypatch):
    from app.db import SubmissionIntent
    from app.services import execution_guard
    svc, created = asyncio.run(approved_intent_service())
    del svc
    # Isolate the SQLite race; production additionally requires the durable guard.
    monkeypatch.setattr(execution_guard, 'assert_owned', lambda: None)
    barrier = threading.Barrier(2)
    def worker():
        local = service()
        local._settings.allow_paper_orders = True
        local._settings.ib_read_only = False
        local._client._paper_order_binding = lambda: (1, 'DU123')
        barrier.wait()
        try:
            try:
                asyncio.run(local._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123')))
                return True
            except TradingValidationError:
                return False
        finally:
            if not database.is_closed():
                database.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: worker(), range(2)))
    assert sum(results) == 1 and SubmissionIntent.select().count() == 1
    assert int(ApprovalMandateStore.get_by_id(created.mandate_id).uses_consumed) == 1
    assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'oca_pair_approval_mandate_consumed').count() == 1


async def test_pair_scope_exposes_and_binds_request_metadata_for_review(db):
    svc = service()
    req = order(requester='operator', request_source='strategy', agent_id='agent', run_id='run', strategy_id='system')
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=req))
    scope = created.oca_pair_scope
    assert (scope.requester, scope.request_source, scope.agent_id, scope.run_id, scope.strategy_id) == (
        'operator', 'strategy', 'agent', 'run', 'system')
    row = ApprovalMandateStore.get_by_id(created.mandate_id)
    context = json.loads(row.request_context_json)
    context['agent_id'] = 'different'
    ApprovalMandateStore.update(request_context_json=json.dumps(context)).where(
        ApprovalMandateStore.mandate_id == created.mandate_id).execute()
    with pytest.raises(TradingValidationError, match='data is invalid'):
        await svc.get_approval_mandate(created.mandate_id)


async def test_pair_scope_rehash_without_matching_order_identity_is_rejected(db):
    from app.models.trading import OcaPairApprovalScope
    from app.services.oca_approval_scope import fingerprint
    svc, created = await approved_intent_service()
    row = ApprovalMandateStore.get_by_id(created.mandate_id)
    context = json.loads(row.request_context_json)
    context['oca_scope']['quantity'] = 4
    altered = OcaPairApprovalScope.model_validate(context['oca_scope'])
    context['oca_scope']['fingerprint'] = fingerprint(altered)
    ApprovalMandateStore.update(request_context_json=json.dumps(context)).where(
        ApprovalMandateStore.mandate_id == created.mandate_id).execute()
    with pytest.raises(TradingValidationError, match='data is invalid'):
        await svc.get_approval_mandate(created.mandate_id)


async def test_pair_scope_rejects_requester_column_inconsistency(db):
    svc = service()
    created = await svc.create_oca_pair_approval_mandate(OcaPairApprovalRequest(order=order(requester='operator')))
    ApprovalMandateStore.update(requester='other').where(ApprovalMandateStore.mandate_id == created.mandate_id).execute()
    with pytest.raises(TradingValidationError, match='data is invalid'):
        await svc.get_approval_mandate(created.mandate_id)


async def test_leg_markers_are_atomic_ordered_and_never_evidence_of_acceptance(db):
    from app.services import execution_guard, oca_leg_journal, submission_journal
    svc, created = await approved_intent_service()
    with execution_guard.hold('test_oca_legs'):
        await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
        def rows():
            return database.execute_sql('SELECT leg_index, state FROM oca_leg_journal ORDER BY leg_index').fetchall()
        assert rows() == [(0, 'planned'), (1, 'planned')]
        with pytest.raises(TradingValidationError):
            oca_leg_journal.mark_attempted(order(), account='DU123', leg=1)
        with pytest.raises(TradingValidationError):
            oca_leg_journal.mark_attempted(order(quantity=3), account='DU123', leg=0)
        with pytest.raises(TradingValidationError):
            oca_leg_journal.mark_attempted(order(), account='DU999', leg=0)
        assert execution_guard.status()['phase'] == 'pre_effect'
        reference = submission_journal.broker_reference('oca', order())
        oca_leg_journal.mark_attempted_reference(f'{reference}-0', account='DU123')
        assert execution_guard.status()['phase'] == 'effect_possible'
        assert rows() == [(0, 'attempted'), (1, 'planned')]
        with pytest.raises(TradingValidationError):
            oca_leg_journal.mark_attempted_reference(f'{reference}-0', account='DU123')
        oca_leg_journal.mark_attempted_reference(f'{reference}-1', account='DU123')
        assert rows() == [(0, 'attempted'), (1, 'attempted')]
        events = AuditEventRecord.select().where(AuditEventRecord.event_type == 'oca_leg_send_attempted')
        assert events.count() == 2 and all(e.status == 'outcome_unknown' for e in events)


async def test_failed_leg_audit_rolls_back_effect_marker_and_leg_state(db):
    from app.services import execution_guard, oca_leg_journal, submission_journal
    svc, created = await approved_intent_service()
    with execution_guard.hold('test_oca_legs'):
        await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
        database.execute_sql("CREATE TRIGGER reject_leg_audit BEFORE INSERT ON audit_event_record "
                             "WHEN NEW.event_type = 'oca_leg_send_attempted' BEGIN SELECT RAISE(ABORT, 'audit failure'); END")
        reference = submission_journal.broker_reference('oca', order())
        with pytest.raises(IntegrityError):
            oca_leg_journal.mark_attempted_reference(f'{reference}-0', account='DU123')
        assert execution_guard.status()['phase'] == 'pre_effect'
        assert database.execute_sql('SELECT state FROM oca_leg_journal ORDER BY leg_index').fetchall() == [('planned',), ('planned',)]


async def test_pair_can_be_marked_not_sent_only_when_both_legs_are_planned(db):
    from app.db import SubmissionIntent
    from app.services import execution_guard, submission_journal
    svc, created = await approved_intent_service()
    with execution_guard.hold('test_oca_presend'):
        await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
        submission_journal.record_pre_send_rejection(
            'oca', order(), account='DU123', reason='oca_pair_rejected_before_send')
        assert SubmissionIntent.get_by_id('pair-1').state == 'not_sent'
        assert submission_journal.unresolved().intents == []
        with pytest.raises(TradingValidationError, match='rejected before submission'):
            submission_journal.replay('oca', order(), account='DU123')


async def test_leg_initialization_failure_rolls_back_mandate_and_intent(db):
    from app.db import SubmissionIntent
    from app.services import execution_guard
    svc, created = await approved_intent_service()
    database.execute_sql("CREATE TRIGGER reject_second_leg BEFORE INSERT ON oca_leg_journal "
                         "WHEN NEW.leg_index = 1 BEGIN SELECT RAISE(ABORT, 'leg failure'); END")
    with execution_guard.hold('test_oca_legs'):
        with pytest.raises(IntegrityError):
            await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
    assert ApprovalMandateStore.get_by_id(created.mandate_id).status == 'approved'
    assert SubmissionIntent.select().count() == 0
    assert database.execute_sql('SELECT COUNT(*) FROM oca_leg_journal').fetchone()[0] == 0
    assert AuditEventRecord.select().where(AuditEventRecord.event_type == 'oca_pair_approval_mandate_consumed').count() == 0


async def test_unresolved_observation_reports_local_legs_without_claiming_broker_outcome(db):
    from app.services import execution_guard, oca_leg_journal, submission_journal
    svc, created = await approved_intent_service()
    with execution_guard.hold('test_oca_legs'):
        await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, 'DU123'))
        reference = submission_journal.broker_reference('oca', order())
        oca_leg_journal.mark_attempted_reference(f'{reference}-0', account='DU123')
        observation = submission_journal.unresolved()
        legs = observation.intents[0].oca_legs
        assert [(leg.leg_index, leg.state) for leg in legs] == [(0, 'attempted'), (1, 'planned')]
        assert all(leg.broker_reference.endswith(f'-{leg.leg_index}') for leg in legs)
        assert 'not broker acknowledgements' in observation.notice
        assert 'not proof of safety' in observation.notice
        with pytest.raises(TradingValidationError, match='outcome is unresolved'):
            submission_journal.replay('oca', order(), account='DU123')
        database.execute_sql('DELETE FROM oca_leg_journal WHERE leg_index = 1')
        assert len(submission_journal.unresolved().intents[0].oca_legs) == 1


@pytest.mark.parametrize("leg", [0, 1])
def test_prepared_pair_checks_actual_broker_leg(db, leg):
    from app.services import execution_guard, oca_safety, submission_journal
    from ib_async import Contract, Order

    async def run():
        svc, created = await approved_intent_service()
        with execution_guard.hold("test_oca_terms"):
            await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, "DU123"))
            reference = submission_journal.broker_reference("oca", order())
            contract = Contract(conId=123, secType="STK")
            broker_order = Order(action="SELL", totalQuantity=2, orderType="LMT" if leg == 0 else "STP",
                                 lmtPrice=110, auxPrice=90, tif="DAY", ocaGroup=f"etrader-exit-{reference}", ocaType=1,
                                 orderRef=f"{reference}-{leg}")
            with oca_safety.prepared_oca_submission(order(), account="DU123", binding=(1, "DU123"), contract_id=123):
                oca_safety.require_oca_leg_terms(contract, broker_order, (1, "DU123"))
                broker_order.totalQuantity = 3
                with pytest.raises(TradingValidationError, match="differs"):
                    oca_safety.require_oca_leg_terms(contract, broker_order, (1, "DU123"))
                broker_order.totalQuantity = 2
                for field, value in (("transmit", False), ("parentId", 42), ("outsideRth", True),
                                     ("allOrNone", True), ("goodTillDate", "20270101"), ("hedgeType", "D")):
                    previous = getattr(broker_order, field)
                    setattr(broker_order, field, value)
                    with pytest.raises(TradingValidationError, match="differs"):
                        oca_safety.require_oca_leg_terms(contract, broker_order, (1, "DU123"))
                    setattr(broker_order, field, previous)
                contract.conId = 456
                with pytest.raises(TradingValidationError, match="differs"):
                    oca_safety.require_oca_leg_terms(contract, broker_order, (1, "DU123"))
    import asyncio
    asyncio.run(run())


async def test_oca_reference_is_bound_before_send_validation(db, monkeypatch):
    from ib_async import Contract, Order
    from app.services import execution_guard, oca_safety, submission_journal
    from app.services.ib_client import IBGatewayClient

    svc, created = await approved_intent_service()
    client = IBGatewayClient(Settings(env="test"))
    checked = []

    def validate(contract, broker_order, binding):
        checked.append(broker_order.orderRef)
        raise TradingValidationError("stop before broker access")

    monkeypatch.setattr(oca_safety, "require_oca_leg_terms", validate)
    with execution_guard.hold("test_oca_reference"):
        await svc._prepare_oca_pair_intent(mandate_id=created.mandate_id, request=order(), binding=(1, "DU123"))
        reference = submission_journal.broker_reference("oca", order())
        with oca_safety.prepared_oca_submission(order(), account="DU123", binding=(1, "DU123"), contract_id=123):
            with pytest.raises(TradingValidationError, match="stop before broker"):
                client._place_bound_paper_order(Contract(conId=123), Order(ocaGroup="pair"),
                                               (1, "DU123"), f"{reference}-0")
            with pytest.raises(TradingValidationError, match="inconsistent"):
                client._place_bound_paper_order(Contract(conId=123), Order(ocaGroup="pair", orderRef="other"),
                                               (1, "DU123"), f"{reference}-0")
    assert checked == [f"{reference}-0"]


@pytest.fixture(autouse=True)
def allow_isolated_fake_broker_boundary(monkeypatch):
    # These tests exercise downstream mechanics with fake brokers only.
    from app.services.risk import account_value_execution_gate
    monkeypatch.setattr(account_value_execution_gate, "require_verified_account_values", lambda: None)
