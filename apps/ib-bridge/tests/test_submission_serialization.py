from datetime import UTC, datetime
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import ClosePositionRequest, OrderPreviewRequest, OrderSubmissionResponse, PositionExitOcaRequest
from app.services.trading import TradingRuntime, TradingService


@pytest.fixture(autouse=True)
def journal_database(tmp_path):
    from app.db import database, initialize_database
    initialize_database(str(tmp_path / "journal.sqlite"))
    yield
    if not database.is_closed():
        database.close()


def service_with_shared_runtime(runtime):
    service = TradingService(Settings(env="test", ib_target_mode="paper", allow_paper_orders=True, ib_read_only=False))
    service._runtime = runtime
    async def binding(): return (1, "DU123")
    async def audit(*args, **kwargs): return None
    service._capture_paper_order_binding = binding
    service._write_audit_event = audit
    service._record_order_lifecycle_from_submission = lambda *args: None
    return service


def order():
    return OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, order_type="LMT", limit_price=10, client_request_id=str(uuid4()))


async def test_concurrent_services_recheck_risk_after_first_submission():
    runtime = TradingRuntime()
    first, second = service_with_shared_runtime(runtime), service_with_shared_runtime(runtime)
    entered = asyncio.Event()
    release = asyncio.Event()
    state = {"open": False, "checks": 0, "sent": 0}
    async def guardrails(request, *, expected_account):
        state["checks"] += 1
        return SimpleNamespace(policy_decision="blocked" if state["open"] else "allowed", con_id=1, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC),
                               blockers=["existing order"] if state["open"] else [])
    async def submit(request, binding, con_id, broker_reference, **kwargs):
        entered.set()
        await release.wait()
        state["open"] = True
        state["sent"] += 1
        return OrderSubmissionResponse(order_id="1", status="Submitted", symbol="AAPL", action="BUY", quantity=1,
                                       order_type="LMT", time_in_force="DAY", broker_account=binding[1],
                                       client_request_id=request.client_request_id)
    for service in (first, second):
        service.get_execution_guardrails = guardrails
        service._submit_normalized_order = submit
    first_task = asyncio.create_task(first.submit_order(order()))
    await entered.wait()
    second_task = asyncio.create_task(second.submit_order(order()))
    await asyncio.sleep(0)
    assert state["checks"] == 1
    release.set()
    await first_task
    with pytest.raises(TradingValidationError, match="existing order"):
        await second_task
    assert state == {"open": True, "checks": 2, "sent": 1}


async def test_submission_lock_is_released_when_risk_check_fails():
    service = service_with_shared_runtime(TradingRuntime())
    calls = 0
    async def guardrails(request, *, expected_account):
        nonlocal calls
        calls += 1
        raise TradingValidationError("missing broker data")
    service.get_execution_guardrails = guardrails
    for _ in range(2):
        with pytest.raises(TradingValidationError, match="missing broker data"):
            await asyncio.wait_for(service.submit_order(order()), timeout=1)
    assert calls == 2


async def test_oca_and_close_share_submission_lock():
    runtime = TradingRuntime()
    service = service_with_shared_runtime(runtime)
    seen = []
    async def oca(_, *, _binding): seen.append("oca")
    async def close(_, *, _binding): seen.append("close")
    service._submit_position_exit_oca_locked = oca
    service._close_symbol_position_locked = close
    await runtime.execution_lock.acquire()
    tasks = [asyncio.create_task(service.submit_position_exit_oca(PositionExitOcaRequest(
                 symbol="AAPL", quantity=1, take_profit_price=2, stop_loss_price=1, client_request_id="oca-test"))),
             asyncio.create_task(service.close_symbol_position(ClosePositionRequest(symbol="AAPL", client_request_id="close-test")))]
    await asyncio.sleep(0)
    assert not seen
    runtime.execution_lock.release()
    await asyncio.gather(*tasks)
    assert set(seen) == {"oca", "close"}


@pytest.fixture(autouse=True)
def isolate_other_controls_from_temporary_account_gate(monkeypatch):
    """Exercise existing controls independently; the real gate has dedicated tests."""
    from app.services.risk import account_value_execution_gate
    monkeypatch.setattr(account_value_execution_gate, "require_verified_account_values", lambda: None)
