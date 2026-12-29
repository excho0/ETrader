from datetime import UTC, datetime
import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.db import IdempotencyRecord, database, initialize_database
from app.models.trading import (ClosePositionRequest, OrderPreviewRequest, OrderSubmissionResponse,
                                PositionExitOcaRequest, ReducePositionRequest)
from app.services import submission_journal as journal
from app.services.trading import TradingRuntime, TradingService


@pytest.fixture
def journal_db(tmp_path):
    path = str(tmp_path / "journal.sqlite")
    initialize_database(path)
    yield path
    if not database.is_closed():
        database.close()


def request(request_id="req-1", quantity=1):
    return OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=quantity, order_type="LMT", limit_price=10,
                               client_request_id=request_id)


def response():
    return OrderSubmissionResponse(order_id="1", status="Submitted", symbol="AAPL", action="BUY", quantity=1,
                                   order_type="LMT", time_in_force="DAY", client_request_id="req-1", broker_account="DU123")


def test_pending_survives_restart_and_blocks_every_new_attempt(journal_db):
    assert journal.begin("order", request(), account="DU123") is None
    pending = journal.unresolved().intents
    assert len(pending) == 1 and pending[0].request_id == "req-1"
    assert pending[0].operation == "order" and pending[0].request["symbol"] == "AAPL"
    assert pending[0].broker_reference == journal.broker_reference("order", request())
    assert len(pending[0].broker_reference) == 26
    assert journal.broker_reference("oca", request()) != pending[0].broker_reference
    assert journal.broker_reference("replace", request()) is None
    database.close()
    initialize_database(journal_db)
    with pytest.raises(TradingValidationError, match="unresolved"):
        journal.replay("order", request(), account="DU123")
    with pytest.raises(TradingValidationError, match="unresolved"):
        journal.begin("order", request("different-id"), account="DU123")
    journal.complete("order", request(), response())
    assert not journal.unresolved().intents
    assert journal.replay("order", request(), account="DU123").idempotent_replay
    with pytest.raises(TradingValidationError, match="different request"):
        journal.replay("order", request(quantity=2), account="DU123")


def test_missing_and_legacy_request_ids_fail_closed(journal_db):
    with pytest.raises(TradingValidationError, match="required"):
        journal.begin("order", request(None), account="DU123")
    IdempotencyRecord.create(client_request_id="old", response_json=response().model_dump_json())
    with pytest.raises(TradingValidationError, match="Legacy"):
        journal.replay("order", request("old"), account="DU123")


def test_concurrent_database_connections_allow_one_pending_intent(journal_db):
    def attempt(i):
        try:
            journal.begin("order", request(f"req-{i}"), account="DU123")
            return True
        except TradingValidationError:
            return False
        finally:
            if not database.is_closed():
                database.close()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))
    assert sum(results) == 1


async def test_exception_after_broker_attempt_blocks_retry_and_other_ids(journal_db):
    service = TradingService(Settings(env="test", ib_target_mode="paper", allow_paper_orders=True, ib_read_only=False))
    service._runtime = TradingRuntime()
    async def binding(): return (1, "DU123")
    async def guardrails(_, *, expected_account): return SimpleNamespace(policy_decision="allowed", con_id=1, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC))
    async def submit(*args, **kwargs): raise ConnectionError("broker response lost")
    service._capture_paper_order_binding = binding
    service.get_execution_guardrails = guardrails
    service._submit_normalized_order = submit
    with pytest.raises(ConnectionError):
        await service.submit_order(request())
    for other in (request(), request("new-id")):
        with pytest.raises(TradingValidationError, match="unresolved"):
            await service.submit_order(other)


async def test_failed_intent_persistence_prevents_broker_submission(journal_db, monkeypatch):
    service = TradingService(Settings(env="test", ib_target_mode="paper", allow_paper_orders=True, ib_read_only=False))
    service._runtime = TradingRuntime()
    sent = []
    async def binding(): return (1, "DU123")
    async def guardrails(_, *, expected_account): return SimpleNamespace(policy_decision="allowed", con_id=1, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC))
    async def submit(*args, **kwargs): sent.append(True)
    def fail(*args, **kwargs): raise OSError("database unavailable")
    service._capture_paper_order_binding = binding
    service.get_execution_guardrails = guardrails
    service._submit_normalized_order = submit
    monkeypatch.setattr(journal, "begin", fail)
    with pytest.raises(OSError, match="database unavailable"):
        await service.submit_order(request())
    assert sent == []


async def test_cancelled_task_after_attempt_remains_unresolved(journal_db):
    service = TradingService(Settings(env="test", ib_target_mode="paper", allow_paper_orders=True, ib_read_only=False))
    service._runtime = TradingRuntime()
    entered = asyncio.Event()
    async def binding(): return (1, "DU123")
    async def guardrails(_, *, expected_account): return SimpleNamespace(policy_decision="allowed", con_id=1, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC))
    async def submit(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    service._capture_paper_order_binding = binding
    service.get_execution_guardrails = guardrails
    service._submit_normalized_order = submit
    task = asyncio.create_task(service.submit_order(request()))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(TradingValidationError, match="unresolved"):
        await service.submit_order(request("new-id"))


async def test_observation_matches_reference_and_account_without_resolving(journal_db):
    journal.begin("order", request(), account="DU123")
    reference = journal.broker_reference("order", request())
    def trade(account, ref):
        return SimpleNamespace(order=SimpleNamespace(account=account, orderRef=ref, orderId=7),
                               orderStatus=SimpleNamespace(status="Submitted"), contract=SimpleNamespace(conId=99))
    def fill(account, ref, exec_id):
        return SimpleNamespace(execution=SimpleNamespace(acctNumber=account, orderRef=ref, orderId=7,
                                                          execId=exec_id, shares=1, price=10))
    async def accounts(): return ["DU123"]
    async def trades(): return [trade("DU123", reference + "-0"), trade("DU999", reference + "-0"),
                                trade("DU123", reference + "-9")]
    async def fills(*, account, include_completed_orders=False):
        assert account == "DU123"
        assert include_completed_orders is True
        return [fill("DU123", reference + "-0", "ok"), fill("DU999", reference + "-0", "wrong")], False
    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(managed_accounts=accounts, risk_open_trades=trades, request_execution_snapshot=fills,
                                       _session_generation=1, is_connected=lambda: True)
    observed = await service.observe_unresolved_submission("req-1")
    assert len(observed.orders) == 1 and observed.orders[0].contract_id == 99
    assert [item.execution_id for item in observed.fills] == ["ok"]
    assert observed.observed_at.tzinfo is not None
    assert "Missing records do not prove" in observed.notice
    with pytest.raises(TradingValidationError, match="unresolved"):
        journal.replay("order", request(), account="DU123")


async def test_observation_includes_only_account_and_reference_matched_completed_orders(journal_db):
    from app.services.bounded_execution_collector import BoundedExecutions, CompletedOrderRecord

    journal.begin("order", request(), account="DU123")
    reference = journal.broker_reference("order", request())
    async def accounts(): return ["DU123"]
    async def no_open_orders(): return []
    async def snapshot(*, account, include_completed_orders=False):
        assert account == "DU123" and include_completed_orders is True
        return BoundedExecutions((), 0, False, completed_orders=(
            CompletedOrderRecord("DU123", 11, 110, 1, reference + "-0", 123, "Filled"),
            CompletedOrderRecord("DU999", 12, 120, 1, reference + "-0", 124, "Cancelled"),
            CompletedOrderRecord("DU123", 13, 130, 1, reference + "-9", 125, "Filled"),
        )), True
    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(managed_accounts=accounts, risk_open_trades=no_open_orders,
        request_execution_snapshot=snapshot, _session_generation=1, is_connected=lambda: True)
    observed = await service.observe_unresolved_submission("req-1")
    assert len(observed.completed_orders) == 1
    row = observed.completed_orders[0]
    assert row.source == "completed" and row.order_id == "11" and row.status == "Filled"
    assert observed.completed_orders_observed_at_least == 0 and not observed.completed_orders_truncated
    assert len(journal.unresolved().intents) == 1
    with pytest.raises(TradingValidationError, match="unresolved"):
        journal.begin("order", request("new-id"), account="DU123")


async def test_observation_rejects_wrong_account(journal_db):
    journal.begin("order", request(), account="DU123")
    async def accounts(): return ["DU999"]
    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(managed_accounts=accounts, _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingValidationError, match="not visible"):
        await service.observe_unresolved_submission("req-1")


async def test_observation_rejects_reconnect_during_initial_account_read(journal_db):
    journal.begin("order", request(), account="DU123")
    client = SimpleNamespace(_session_generation=1, is_connected=lambda: True)
    async def accounts():
        client._session_generation += 1
        return ["DU123"]
    async def trades():
        pytest.fail("must reject the changed session before observing broker orders")
    client.managed_accounts = accounts
    client.risk_open_trades = trades
    service = TradingService(Settings(env="test"))
    service._client = client
    with pytest.raises(TradingValidationError, match="changed during managed-account verification"):
        await service.observe_unresolved_submission("req-1")


async def test_observation_rejects_reconnect_during_snapshot(journal_db):
    journal.begin("order", request(), account="DU123")
    async def accounts(): return ["DU123"]
    async def trades():
        client._session_generation += 1
        return []
    async def fills(*, account, include_completed_orders=False): return [], False
    client = SimpleNamespace(managed_accounts=accounts, risk_open_trades=trades, request_execution_snapshot=fills,
                             _session_generation=1, is_connected=lambda: True)
    service = TradingService(Settings(env="test"))
    service._client = client
    with pytest.raises(TradingValidationError, match="session changed"):
        await service.observe_unresolved_submission("req-1")


def test_upgrade_preserves_legacy_unresolved_intent(tmp_path):
    import sqlite3
    path = str(tmp_path / "legacy.sqlite")
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE submission_intent (request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, operation TEXT NOT NULL, request_json TEXT NOT NULL, state TEXT NOT NULL, response_json TEXT, created_at TEXT NOT NULL)")
    connection.execute("INSERT INTO submission_intent VALUES ('old', 'hash', 'order', '{}', 'pending', NULL, '2026-12-07 00:00:00')")
    connection.commit()
    connection.close()
    initialize_database(path)
    try:
        legacy = journal.unresolved().intents[0]
        assert legacy.request_id == "old" and legacy.account is None and legacy.broker_reference is None
        with pytest.raises(TradingValidationError, match="unresolved"):
            journal.begin("order", request("new"), account="DU123")
    finally:
        if not database.is_closed():
            database.close()


def test_reference_collision_fails_before_broker_use(journal_db, monkeypatch):
    from peewee import IntegrityError
    monkeypatch.setattr(journal, "broker_reference", lambda *args: "ETcollision")
    journal.begin("order", request(), account="DU123")
    journal.complete("order", request(), response())
    with pytest.raises(IntegrityError):
        journal.begin("order", request("another-id"), account="DU123")


async def test_missing_broker_ack_keeps_durable_intent_unresolved(journal_db):
    from eventkit import Event

    service = TradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True,
                                      ib_read_only=False, ib_request_timeout_seconds=0.02))
    service._runtime = TradingRuntime()
    async def binding(): return (1, 'DU123')
    async def guardrails(_, *, expected_account): return SimpleNamespace(policy_decision='allowed', con_id=1, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC))
    async def place(**kwargs):
        return SimpleNamespace(order=SimpleNamespace(orderId=1, account='DU123', orderRef=kwargs['broker_reference'] + '-0'),
                               contract=SimpleNamespace(conId=1), orderStatus=SimpleNamespace(status='PendingSubmit'))
    service._capture_paper_order_binding = binding
    service.get_execution_guardrails = guardrails
    service._client = SimpleNamespace(connected_mode='paper', ib=SimpleNamespace(orderStatusEvent=Event()),
                                      _paper_order_binding=lambda: (1, 'DU123'), place_order=place)
    with pytest.raises(TradingValidationError, match='acknowledgement incomplete'):
        await service.submit_order(request())
    assert journal.unresolved().intents[0].request_id == 'req-1'
    with pytest.raises(TradingValidationError, match='unresolved'):
        await service.submit_order(request('different-id'))


def test_pre_send_rejection_is_terminal_but_request_id_cannot_be_reused(journal_db):
    journal.begin('order', request(), account='DU123')
    journal.record_pre_send_rejection('order', request(), account='DU123', reason='quote_rejected_before_send')
    assert journal.unresolved().intents == []
    database.close()
    initialize_database(journal_db)
    with pytest.raises(TradingValidationError, match='rejected before submission'):
        journal.replay('order', request(), account="DU123")
    assert journal.begin('order', request('new-id'), account='DU123') is None


@pytest.mark.parametrize('account,changed', [('DU999', False), ('DU123', True)])
def test_pre_send_rejection_does_not_resolve_mismatched_intent(journal_db, account, changed):
    journal.begin('order', request(), account='DU123')
    with pytest.raises(TradingValidationError, match='journal changed'):
        journal.record_pre_send_rejection('order', request(quantity=2) if changed else request(), account=account, reason='quote_rejected_before_send')
    with pytest.raises(TradingValidationError, match='unresolved'):
        journal.begin('order', request('new-id'), account='DU123')


def test_unknown_journal_state_is_not_treated_as_terminal(journal_db):
    from app.db import SubmissionIntent
    journal.begin('order', request(), account='DU123')
    SubmissionIntent.update(state='unknown').where(SubmissionIntent.request_id == 'req-1').execute()
    assert len(journal.unresolved().intents) == 1
    with pytest.raises(TradingValidationError, match='unresolved'):
        journal.begin('order', request('new-id'), account='DU123')


async def test_known_pre_send_rejection_does_not_block_other_request_ids(journal_db):
    from app.core.errors import PreSendQuoteRejected
    service = TradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    service._runtime = TradingRuntime()
    async def binding(): return (1, 'DU123')
    async def guardrails(_, *, expected_account):
        return SimpleNamespace(policy_decision='allowed', con_id=1, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC), bid_received_at=None, ask_received_at=None)
    async def submit(*args, **kwargs): raise PreSendQuoteRejected('expired before submission')
    service._capture_paper_order_binding = binding
    service.get_execution_guardrails = guardrails
    service._submit_normalized_order = submit
    req = OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='MKT', client_request_id='mkt-1')
    with pytest.raises(PreSendQuoteRejected):
        await service.submit_order(req)
    assert journal.unresolved().intents == []
    assert journal.begin('order', request('new-id'), account='DU123') is None


async def test_pending_fx_pre_send_rejection_is_recorded_as_unsent(journal_db):
    from app.core.errors import PreSendFxObservationRejected
    service = TradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    service._runtime = TradingRuntime()
    stamp = datetime.now(UTC)
    submitted = {}
    async def binding(): return (1, 'DU123')
    async def guardrails(_, *, expected_account):
        return SimpleNamespace(policy_decision='allowed', con_id=1, account_summary_source='request_scoped',
            account_summary_observed_at=datetime.now(UTC), bid_received_at=None, ask_received_at=None,
            fx_conversion_source='live_paper_quote', fx_conversion_contract_id=54321,
            fx_conversion_session_generation=1, fx_conversion_bid_received_at=stamp,
            fx_conversion_ask_received_at=stamp, other_open_order_fx_quotes=[])
    async def submit(*args, **kwargs):
        submitted.update(kwargs)
        raise PreSendFxObservationRejected('stale conversion FX quote')
    service._capture_paper_order_binding = binding
    service.get_execution_guardrails = guardrails
    service._submit_normalized_order = submit
    req = request('pending-fx-stale')
    with pytest.raises(PreSendFxObservationRejected):
        await service.submit_order(req)
    assert submitted['fx_quote_times'] == ((1, stamp, stamp),)
    assert journal.unresolved().intents == []
    assert journal.begin('order', request('other-id'), account='DU123') is None


@pytest.mark.parametrize('generation', [None, 2])
async def test_primary_fx_evidence_without_matching_session_never_creates_intent(journal_db, generation):
    service = TradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    service._runtime = TradingRuntime()
    async def binding(): return (1, 'DU123')
    async def guardrails(_, *, expected_account):
        stamp = datetime.now(UTC)
        return SimpleNamespace(policy_decision='allowed', con_id=1, account_summary_source='request_scoped',
            account_summary_observed_at=stamp, fx_conversion_source='live_paper_quote',
            fx_conversion_session_generation=generation, fx_conversion_bid_received_at=stamp,
            fx_conversion_ask_received_at=stamp, other_open_order_fx_quotes=[])
    async def submit(*_args, **_kwargs): pytest.fail('submission must stop before writing an intent')
    service._capture_paper_order_binding = binding
    service.get_execution_guardrails = guardrails
    service._submit_normalized_order = submit
    with pytest.raises(TradingValidationError, match='session generation|different broker session'):
        await service.submit_order(request('fx-no-session-generation'))
    assert journal.unresolved().intents == []
    from app.db import SubmissionIntent
    assert SubmissionIntent.select().count() == 0


async def test_failure_to_persist_pre_send_result_keeps_intent_blocking(journal_db, monkeypatch):
    from app.core.errors import PreSendQuoteRejected
    service = TradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    service._runtime = TradingRuntime()
    async def binding(): return (1, 'DU123')
    async def guardrails(_, *, expected_account):
        return SimpleNamespace(policy_decision='allowed', con_id=1, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC), bid_received_at=None, ask_received_at=None)
    async def submit(*args, **kwargs): raise PreSendQuoteRejected('expired')
    def fail(*args, **kwargs): raise OSError('storage failed')
    service._capture_paper_order_binding = binding
    service.get_execution_guardrails = guardrails
    service._submit_normalized_order = submit
    monkeypatch.setattr(journal, 'record_pre_send_rejection', fail)
    req = OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='MKT', client_request_id='mkt-1')
    with pytest.raises(OSError, match='storage failed'):
        await service.submit_order(req)
    with pytest.raises(TradingValidationError, match='unresolved'):
        journal.begin('order', request('new-id'), account='DU123')


async def test_expired_quote_is_recorded_unsent_on_real_single_order_path(journal_db, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from eventkit import Event
    from ib_async import Contract
    from app.core.errors import PreSendQuoteRejected
    from app.services.ib_client import IBGatewayClient
    from app.services.products.stocks import StockProductAdapter

    settings = Settings(env='test', ib_target_mode='paper', ib_paper_account='DU123',
                        allow_paper_orders=True, ib_read_only=False, risk_quote_max_age_seconds=1)
    service = TradingService(settings)
    service._runtime = TradingRuntime()
    client = IBGatewayClient(settings)
    sent = []
    client._ib = SimpleNamespace(isConnected=lambda: True, managedAccounts=lambda: ['DU123'],
        orderStatusEvent=Event(), placeOrder=lambda *args: sent.append(args))
    client._connected_mode = 'paper'
    client._session_generation = 1
    service._client = client
    async def qualification(*_): return Contract(conId=10, secType='STK')
    monkeypatch.setattr(StockProductAdapter, 'qualify_contract', qualification)
    async def guardrails(_, *, expected_account):
        old = datetime.now(UTC) - timedelta(seconds=2)
        return SimpleNamespace(policy_decision='allowed', con_id=10, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC), bid_received_at=old, ask_received_at=old)
    service.get_execution_guardrails = guardrails
    req = OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='MKT', client_request_id='mkt-real-path')
    with pytest.raises(PreSendQuoteRejected):
        await service.submit_order(req)
    assert sent == [] and journal.unresolved().intents == []
    with pytest.raises(TradingValidationError, match='rejected before submission'):
        journal.replay('order', req, account="DU123")


@pytest.mark.parametrize(('operation', 'method', 'payload'), [
    ('order', 'submit_order', request('bound-order')),
    ('reduce', 'submit_reduce_position', ReducePositionRequest(symbol='AAPL', quantity=1, client_request_id='bound-reduce')),
    ('oca', 'submit_position_exit_oca', PositionExitOcaRequest(symbol='AAPL', quantity=1, take_profit_price=2, stop_loss_price=1, client_request_id='bound-oca')),
    ('close', 'close_symbol_position', ClosePositionRequest(symbol='AAPL', client_request_id='bound-close')),
])
async def test_replay_requires_the_same_verified_account(journal_db, operation, method, payload):
    journal.begin(operation, payload, account='DU123')
    journal.complete(operation, payload, response().model_copy(update={"client_request_id": payload.client_request_id}))
    service = TradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    service._runtime = TradingRuntime()
    account = 'DU123'
    async def binding():
        return (1, account)
    service._capture_paper_order_binding = binding
    assert (await getattr(service, method)(payload)).idempotent_replay
    account = 'DU999'
    with pytest.raises(TradingValidationError, match='different broker account'):
        await getattr(service, method)(payload)
    with pytest.raises(TradingValidationError, match='different broker account'):
        journal.begin(operation, payload, account='DU999')


async def test_unresolved_observation_rejects_account_change_without_reconnect(journal_db):
    journal.begin("order", request(), account="DU123")
    calls = 0
    async def accounts():
        nonlocal calls
        calls += 1
        return ["DU123"] if calls == 1 else ["DU123", "DU999"]
    async def empty(): return []
    async def execution_snapshot(*, account, include_completed_orders=False): return [], False
    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(managed_accounts=accounts, risk_open_trades=empty,
                                       request_execution_snapshot=execution_snapshot,
                                       _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingValidationError, match="managed accounts changed"):
        await service.observe_unresolved_submission("req-1")
    assert len(journal.unresolved().intents) == 1


async def test_isolated_history_does_not_resolve_missing_cached_submission(journal_db):
    from app.services.bounded_execution_collector import BoundedExecutions

    journal.begin('order', request(), account='DU123')
    reference = journal.broker_reference('order', request())
    execution = SimpleNamespace(acctNumber='DU123', execId='test.01', orderId=10, clientId=1, permId=100,
                                orderRef=reference, shares=1, price=10, side='BOT', time=datetime.now(UTC))
    contract = SimpleNamespace(secType='STK', conId=123, symbol='AAPL', currency='USD', multiplier='1')
    async def accounts(): return ['DU123']
    async def empty(): return []
    async def snapshot(*, account, include_completed_orders=False):
        return BoundedExecutions((SimpleNamespace(execution=execution, contract=contract),), 1, False), True
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(managed_accounts=accounts, risk_open_trades=empty, open_trades=empty, fills=empty,
        request_execution_snapshot=snapshot, _session_generation=1, is_connected=lambda: True,
        connected_mode='paper', ib=object())
    observed = await service.get_broker_execution_snapshot()
    assert len(observed.executions) == 1 and not observed.authorizes_trading
    cached = await service.observe_unresolved_submission('req-1')
    assert not cached.orders and not cached.fills and 'does not resolve' in cached.notice
    assert len(journal.unresolved().intents) == 1
    with pytest.raises(TradingValidationError, match='unresolved'):
        journal.begin('order', request('new-id'), account='DU123')


@pytest.mark.parametrize('bracket', [False, True])
async def test_expired_account_observation_at_first_broker_call_records_not_sent(journal_db, monkeypatch, bracket):
    from eventkit import Event
    from ib_async import Contract, Order
    from app.core.errors import PreSendAccountObservationRejected
    from app.services.ib_client import IBGatewayClient
    from app.services.products.stocks import StockProductAdapter

    settings = Settings(env='test', ib_target_mode='paper', ib_paper_account='DU123',
                        allow_paper_orders=True, ib_read_only=False, risk_account_observation_max_age_seconds=0.05)
    service = TradingService(settings)
    service._runtime = TradingRuntime()
    client = IBGatewayClient(settings)
    sent = []
    client._ib = SimpleNamespace(isConnected=lambda: True, managedAccounts=lambda: ['DU123'],
        orderStatusEvent=Event(), placeOrder=lambda *args: sent.append(args),
        bracketOrder=lambda **kwargs: [Order(orderType='LMT'), Order(orderType='LMT'), Order(orderType='STP')])
    client._connected_mode = 'paper'
    client._session_generation = 1
    service._client = client
    async def qualification(*_):
        await asyncio.sleep(0.07)
        return Contract(conId=10, secType='STK')
    monkeypatch.setattr(StockProductAdapter, 'qualify_contract', qualification)
    async def guardrails(_, *, expected_account):
        return SimpleNamespace(policy_decision='allowed', con_id=10, account_summary_source='request_scoped',
                               account_summary_observed_at=datetime.now(UTC))
    service.get_execution_guardrails = guardrails
    req = OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, client_request_id='late-account',
                              order_type='BRACKET' if bracket else 'LMT', limit_price=None if bracket else 10,
                              entry_limit_price=10 if bracket else None, take_profit_price=12 if bracket else None,
                              stop_price=8 if bracket else None)
    with pytest.raises(PreSendAccountObservationRejected):
        await service.submit_order(req)
    assert sent == [] and journal.unresolved().intents == []
    from app.db import SubmissionIntent
    row = SubmissionIntent.get_by_id('late-account')
    assert row.state == 'not_sent' and 'account_observation_rejected_before_send' in row.response_json
    with pytest.raises(TradingValidationError, match='rejected before submission'):
        journal.replay('order', req, account='DU123')


async def test_second_bracket_broker_exception_does_not_mark_intent_unsent(journal_db, monkeypatch):
    from eventkit import Event
    from ib_async import Contract, Order
    from app.core.errors import PreSendAccountObservationRejected
    from app.services import execution_guard
    from app.services.ib_client import IBGatewayClient
    from app.services.products.stocks import StockProductAdapter

    settings = Settings(env='test', ib_target_mode='paper', ib_paper_account='DU123',
                        allow_paper_orders=True, ib_read_only=False)
    service = TradingService(settings)
    service._runtime = TradingRuntime()
    client = IBGatewayClient(settings)
    calls = []
    def place(contract, order):
        calls.append(order)
        if len(calls) == 2:
            raise PreSendAccountObservationRejected('unexpected broker failure')
        return SimpleNamespace(contract=contract, order=order)
    client._ib = SimpleNamespace(isConnected=lambda: True, managedAccounts=lambda: ['DU123'],
        orderStatusEvent=Event(), placeOrder=place,
        bracketOrder=lambda **kwargs: [Order(orderType='LMT'), Order(orderType='LMT'), Order(orderType='STP')])
    client._connected_mode = 'paper'
    client._session_generation = 1
    service._client = client
    async def qualification(*_): return Contract(conId=10, secType='STK')
    monkeypatch.setattr(StockProductAdapter, 'qualify_contract', qualification)
    async def guardrails(_, *, expected_account):
        return SimpleNamespace(policy_decision='allowed', con_id=10, account_summary_source='request_scoped',
                               account_summary_observed_at=datetime.now(UTC))
    service.get_execution_guardrails = guardrails
    req = OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, client_request_id='partial-bracket',
                              order_type='BRACKET', entry_limit_price=10, take_profit_price=12, stop_price=8)
    with pytest.raises(TradingValidationError, match='outcome is uncertain'):
        await service.submit_order(req)
    assert len(calls) == 2 and journal.unresolved().intents[0].request_id == 'partial-bracket'
    assert execution_guard.status()['phase'] == 'effect_possible'


@pytest.mark.parametrize(('source', 'timestamp'), [
    ('unavailable', datetime.now(UTC)), ('request_scoped', None),
    ('request_scoped', datetime(2000, 1, 1, tzinfo=UTC)),
    ('request_scoped', datetime(2999, 1, 1, tzinfo=UTC)),
])
async def test_invalid_account_receipt_never_creates_intent_or_sends(journal_db, source, timestamp):
    service = TradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    service._runtime = TradingRuntime()
    sent = []
    async def binding(): return (1, 'DU123')
    async def guardrails(_, *, expected_account):
        return SimpleNamespace(policy_decision='allowed', con_id=1, account_summary_source=source,
                               account_summary_observed_at=timestamp)
    async def submit(*args, **kwargs): sent.append(True)
    service._capture_paper_order_binding = binding
    service.get_execution_guardrails = guardrails
    service._submit_normalized_order = submit
    with pytest.raises(TradingValidationError):
        await service.submit_order(request())
    from app.db import SubmissionIntent
    assert sent == [] and SubmissionIntent.select().count() == 0


async def test_expiry_after_guard_write_keeps_guard_even_when_no_order_sent(journal_db, monkeypatch):
    from eventkit import Event
    from ib_async import Contract
    from app.core.errors import PreSendAccountObservationRejected
    from app.services import execution_guard
    from app.services.ib_client import IBGatewayClient
    from app.services.products.stocks import StockProductAdapter
    from app.services.risk import account_observation_deadline

    settings = Settings(env='test', ib_target_mode='paper', ib_paper_account='DU123',
                        allow_paper_orders=True, ib_read_only=False)
    service = TradingService(settings)
    service._runtime = TradingRuntime()
    client = IBGatewayClient(settings)
    sent = []
    client._ib = SimpleNamespace(isConnected=lambda: True, managedAccounts=lambda: ['DU123'],
                                  orderStatusEvent=Event(), placeOrder=lambda *args: sent.append(args))
    client._connected_mode = 'paper'
    client._session_generation = 1
    service._client = client
    async def qualification(*_): return Contract(conId=10, secType='STK')
    monkeypatch.setattr(StockProductAdapter, 'qualify_contract', qualification)
    async def guardrails(_, *, expected_account):
        return SimpleNamespace(policy_decision='allowed', con_id=10, account_summary_source='request_scoped',
                               account_summary_observed_at=datetime.now(UTC))
    service.get_execution_guardrails = guardrails
    original = account_observation_deadline.require_recent_account_observation
    count = []
    def expire_after_guard(*args):
        count.append(True)
        if len(count) == 3:
            raise PreSendAccountObservationRejected('expired after guard write')
        original(*args)
    monkeypatch.setattr(account_observation_deadline, 'require_recent_account_observation', expire_after_guard)
    with pytest.raises(PreSendAccountObservationRejected, match='after guard write'):
        await service.submit_order(request())
    assert sent == [] and journal.unresolved().intents == []
    assert execution_guard.status()['phase'] == 'effect_possible'


@pytest.fixture(autouse=True)
def isolate_other_controls_from_temporary_account_gate(monkeypatch):
    """Exercise existing controls independently; the real gate has dedicated tests."""
    from app.services.risk import account_value_execution_gate
    monkeypatch.setattr(account_value_execution_gate, "require_verified_account_values", lambda: None)


@pytest.mark.parametrize("changes", [{"broker_account": "DU999"}, {"client_request_id": "other"}, {"broker_account": None}])
def test_completion_rejects_mismatched_response_without_clearing_intent(journal_db, changes):
    journal.begin("order", request(), account="DU123")
    with pytest.raises(TradingValidationError, match="does not match"):
        journal.complete("order", request(), response().model_copy(update=changes))
    assert len(journal.unresolved().intents) == 1
    with pytest.raises(TradingValidationError, match="unresolved"):
        journal.begin("order", request("other"), account="DU123")


@pytest.mark.parametrize("changes", [{"broker_account": "DU999"}, {"client_request_id": "other"}, {"broker_account": None}])
def test_replay_rejects_legacy_or_corrupted_response_identity(journal_db, changes):
    from app.db import SubmissionIntent
    journal.begin("order", request(), account="DU123")
    journal.complete("order", request(), response())
    corrupted = response().model_copy(update=changes).model_dump_json()
    SubmissionIntent.update(response_json=corrupted).where(SubmissionIntent.request_id == "req-1").execute()
    with pytest.raises(TradingValidationError, match="identity is unverified"):
        journal.replay("order", request(), account="DU123")
