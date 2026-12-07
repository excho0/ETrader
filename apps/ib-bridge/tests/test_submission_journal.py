import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.db import IdempotencyRecord, database, initialize_database
from app.models.trading import OrderPreviewRequest, OrderSubmissionResponse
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
                                   order_type="LMT", time_in_force="DAY", client_request_id="req-1")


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
        journal.replay("order", request())
    with pytest.raises(TradingValidationError, match="unresolved"):
        journal.begin("order", request("different-id"), account="DU123")
    journal.complete("order", request(), response())
    assert not journal.unresolved().intents
    assert journal.replay("order", request()).idempotent_replay
    with pytest.raises(TradingValidationError, match="different request"):
        journal.replay("order", request(quantity=2))


def test_missing_and_legacy_request_ids_fail_closed(journal_db):
    with pytest.raises(TradingValidationError, match="required"):
        journal.begin("order", request(None), account="DU123")
    IdempotencyRecord.create(client_request_id="old", response_json=response().model_dump_json())
    with pytest.raises(TradingValidationError, match="Legacy"):
        journal.replay("order", request("old"))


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
    async def guardrails(_, *, expected_account): return SimpleNamespace(policy_decision="allowed", con_id=1)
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
    async def guardrails(_, *, expected_account): return SimpleNamespace(policy_decision="allowed", con_id=1)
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
    async def guardrails(_, *, expected_account): return SimpleNamespace(policy_decision="allowed", con_id=1)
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
    async def fills(): return [fill("DU123", reference + "-0", "ok"), fill("DU999", reference + "-0", "wrong")]
    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(managed_accounts=accounts, open_trades=trades, fills=fills,
                                       _session_generation=1, is_connected=lambda: True)
    observed = await service.observe_unresolved_submission("req-1")
    assert len(observed.orders) == 1 and observed.orders[0].contract_id == 99
    assert [item.execution_id for item in observed.fills] == ["ok"]
    assert "Missing records do not prove" in observed.notice
    with pytest.raises(TradingValidationError, match="unresolved"):
        journal.replay("order", request())


async def test_observation_rejects_wrong_account(journal_db):
    journal.begin("order", request(), account="DU123")
    async def accounts(): return ["DU999"]
    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(managed_accounts=accounts)
    with pytest.raises(TradingValidationError, match="not visible"):
        await service.observe_unresolved_submission("req-1")


async def test_observation_rejects_reconnect_during_snapshot(journal_db):
    journal.begin("order", request(), account="DU123")
    async def accounts(): return ["DU123"]
    async def trades():
        client._session_generation += 1
        return []
    async def fills(): return []
    client = SimpleNamespace(managed_accounts=accounts, open_trades=trades, fills=fills,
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


async def test_refreshed_observation_reports_each_source_without_clearing(journal_db):
    journal.begin("order", request(), account="DU123")
    reference = journal.broker_reference("order", request()) + "-0"
    trade = SimpleNamespace(order=SimpleNamespace(account="DU123", orderRef=reference, orderId=7),
                            orderStatus=SimpleNamespace(status="Filled"), contract=SimpleNamespace(conId=99))
    async def accounts(): return ["DU123"]
    async def refresh(account):
        assert account == "DU123"
        return ({"open_orders": [], "completed_orders": [trade], "executions": []},
                {"open_orders": "received", "completed_orders": "received", "executions": "error"})
    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(managed_accounts=accounts, refresh_submission_observations=refresh,
                                       _session_generation=1, is_connected=lambda: True)
    result = await service.observe_unresolved_submission("req-1", refresh=True)
    assert result.orders[0].source == "completed_orders"
    assert result.source_status["executions"] == "error"
    assert "not proof of completeness" in result.notice
    with pytest.raises(TradingValidationError, match="unresolved"):
        journal.replay("order", request())


async def test_observation_rejects_account_disappearing_during_read(journal_db):
    journal.begin("order", request(), account="DU123")
    calls = 0
    async def accounts():
        nonlocal calls
        calls += 1
        return ["DU123"] if calls == 1 else []
    async def empty(): return []
    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(managed_accounts=accounts, open_trades=empty, fills=empty,
                                      _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingValidationError, match="account disappeared"):
        await service.observe_unresolved_submission("req-1")


async def test_missing_broker_ack_keeps_durable_intent_unresolved(journal_db):
    from eventkit import Event

    service = TradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True,
                                      ib_read_only=False, ib_request_timeout_seconds=0.02))
    service._runtime = TradingRuntime()
    async def binding(): return (1, 'DU123')
    async def guardrails(_, *, expected_account): return SimpleNamespace(policy_decision='allowed', con_id=1)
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
