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
    assert journal.begin("order", request()) is None
    pending = journal.unresolved().intents
    assert len(pending) == 1 and pending[0].request_id == "req-1"
    assert pending[0].operation == "order" and pending[0].request["symbol"] == "AAPL"
    database.close()
    initialize_database(journal_db)
    with pytest.raises(TradingValidationError, match="unresolved"):
        journal.replay("order", request())
    with pytest.raises(TradingValidationError, match="unresolved"):
        journal.begin("order", request("different-id"))
    journal.complete("order", request(), response())
    assert not journal.unresolved().intents
    assert journal.replay("order", request()).idempotent_replay
    with pytest.raises(TradingValidationError, match="different request"):
        journal.replay("order", request(quantity=2))


def test_missing_and_legacy_request_ids_fail_closed(journal_db):
    with pytest.raises(TradingValidationError, match="required"):
        journal.begin("order", request(None))
    IdempotencyRecord.create(client_request_id="old", response_json=response().model_dump_json())
    with pytest.raises(TradingValidationError, match="Legacy"):
        journal.replay("order", request("old"))


def test_concurrent_database_connections_allow_one_pending_intent(journal_db):
    def attempt(i):
        try:
            journal.begin("order", request(f"req-{i}"))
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
    async def submit(*args): raise ConnectionError("broker response lost")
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
    async def submit(*args): sent.append(True)
    def fail(*args): raise OSError("database unavailable")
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
    async def submit(*args):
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
