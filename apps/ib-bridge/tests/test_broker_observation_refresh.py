import asyncio

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient


class FakeIB:
    def __init__(self):
        self.calls = []
        self.block = False
        self.started = asyncio.Event()
    def isConnected(self): return True
    async def reqAllOpenOrdersAsync(self):
        self.calls.append("open")
        self.started.set()
        if self.block:
            await asyncio.Event().wait()
        return ["open-order"]
    async def reqCompletedOrdersAsync(self, api_only):
        assert api_only is False
        self.calls.append("completed")
        return ["completed-order"]
    async def reqExecutionsAsync(self, execution_filter):
        self.calls.append(("executions", execution_filter.acctCode))
        return ["execution"]


def make_client(timeout=1):
    client = IBGatewayClient(Settings(env="test", ib_request_timeout_seconds=timeout))
    client._ib = FakeIB()
    client._session_generation = 1
    return client


async def test_requests_sources_sequentially_for_account():
    client = make_client()
    result, status = await client.refresh_submission_observations("DU123")
    assert client._ib.calls == ["open", "completed", ("executions", "DU123")]
    assert all(value == "received" for value in status.values())
    assert result["open_orders"] == ["open-order"] and result["executions"] == ["execution"]


async def test_timeout_prevents_reusing_ambiguous_singleton_until_reconnect():
    client = make_client(timeout=0.01)
    client._ib.block = True
    result, status = await client.refresh_submission_observations("DU123")
    assert not result["open_orders"] and status == {"open_orders": "timeout", "completed_orders": "not_attempted", "executions": "not_attempted"}
    with pytest.raises(TradingValidationError, match="reconnect"):
        await client.refresh_submission_observations("DU123")
    assert client._ib.calls == ["open"]
    client._session_generation += 1
    client._ib.block = False
    _, status = await client.refresh_submission_observations("DU123")
    assert all(value == "received" for value in status.values())


async def test_cancelled_refresh_prevents_reuse_on_same_connection():
    client = make_client()
    client._ib.block = True
    task = asyncio.create_task(client.refresh_submission_observations("DU123"))
    await client._ib.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(TradingValidationError, match="reconnect"):
        await client.refresh_submission_observations("DU123")


async def test_source_error_preserves_partial_and_does_not_claim_completion():
    client = make_client()
    async def fail(_): raise RuntimeError("broker rejected")
    client._ib.reqCompletedOrdersAsync = fail
    result, status = await client.refresh_submission_observations("DU123")
    assert result["open_orders"] == ["open-order"]
    assert status == {"open_orders": "received", "completed_orders": "error", "executions": "not_attempted"}
