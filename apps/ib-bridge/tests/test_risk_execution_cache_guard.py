import pytest
from ib_async import IB

from app.core.config import Settings
from app.core.errors import TradingConnectionError
from app.services.ib_client import IBGatewayClient
from app.services.risk_execution_cache_guard import RiskExecutionCacheDecoderGuard


def make_client():
    client = IBGatewayClient(Settings(env="test", ib_request_timeout_seconds=0.1))
    broker = IB()
    broker.isConnected = lambda: True
    client._ib = broker
    client._session_generation = 1
    client.is_connected = lambda: True

    async def connected():
        return None

    client.ensure_connected = connected
    guard = RiskExecutionCacheDecoderGuard(client, broker, generation=1)
    client._risk_execution_cache_guard = guard
    return client, broker, guard


def execution_fields(req_id):
    return ["11", str(req_id), "10", "123", "ABC", "FUT", "202612", "0", "", "100",
            "GLOBEX", "USD", "ABCZ6", "ABC", "e.01", "20261208 12:00:00", "DU1",
            "GLOBEX", "BOT", "2", "2.5", "12", "4", "0", "2", "2.5", "ref", "", "0", "", "1"]


@pytest.mark.parametrize(
    ("message_id", "fields"),
    [
        (11, ["11", "1", "PRIVATE_MALFORMED_EXECUTION_ROW"]),
        (59, ["59", "1", "e.01", "PRIVATE_MALFORMED_COMMISSION", "USD", "0", "0", "0"]),
    ],
)
async def test_malformed_persistent_execution_callback_invalidates_fill_reads(message_id, fields, caplog):
    client, broker, guard = make_client()

    broker.client.decoder.interpret(fields)

    with pytest.raises(TradingConnectionError, match="execution cache is invalid"):
        await client.fills()
    assert "PRIVATE_MALFORMED" not in caplog.text
    guard.restore()


async def test_malformed_live_execution_invalidates_snapshot_even_when_end_follows(caplog):
    client, broker, guard = make_client()
    decoder = broker.client.decoder
    broker.client.getReqId = lambda: 88
    broker.client.serverVersion = lambda: 177

    def request(req_id, _query):
        decoder.interpret(execution_fields(req_id))
        decoder.interpret(["11", str(req_id), "10", "PRIVATE_MALFORMED_EXECUTION_ROW"])
        decoder.interpret(["55", "1", str(req_id)])

    broker.client.reqExecutions = request

    with pytest.raises(TradingConnectionError, match="execution cache is invalid"):
        await client.request_execution_snapshot(account="DU1")
    assert "PRIVATE_MALFORMED" not in caplog.text
    assert decoder.handlers[11] is guard.guards[11]
    guard.restore()


def test_restore_preserves_callbacks_replaced_by_another_owner():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    guard = RiskExecutionCacheDecoderGuard(client, broker, generation=1)

    def replacement(fields):
        return None

    broker.client.decoder.handlers[11] = replacement
    guard.restore()

    assert broker.client.decoder.handlers[11] is replacement
    assert broker.client.decoder.handlers[59] is guard.originals[59]


