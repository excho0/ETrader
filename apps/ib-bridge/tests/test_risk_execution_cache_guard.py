import pytest
from ib_async import IB

from app.core.config import Settings
from app.core.errors import TradingConnectionError
from app.services.ib_client import IBGatewayClient
from app.services.risk_execution_cache_guard import RiskExecutionCacheDecoderGuard


def make_client():
    client = IBGatewayClient(Settings(
        env="test", ib_request_timeout_seconds=0.1, ib_execution_observer_client_id=12
    ))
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


def dispatch_execution(decoder, *, malformed=False):
    """Feed equivalent execution details through the supported decoder API."""
    if hasattr(decoder, "interpret"):
        if malformed:
            decoder.interpret(["11", "1", "PRIVATE_MALFORMED_EXECUTION_ROW"])
        else:
            decoder.interpret([
                "11", "1", "10", "123", "ABC", "STK", "", "0", "", "1", "SMART", "USD",
                "ABC", "ABC", "e.01", "20261214 12:00:00", "DU1", "SMART", "BOT", "1", "10.5",
                "12", "4", "0", "1", "10.5", "ref", "", "0", "", "0",
            ])
        return

    proto = decoder._protoDispatch[11].protoClass()
    proto.reqId = 1
    proto.contract.conId = 123
    proto.contract.symbol = "ABC"
    proto.contract.secType = "STK"
    proto.contract.exchange = "SMART"
    proto.contract.currency = "USD"
    proto.execution.orderId = 10
    proto.execution.execId = "PRIVATE_MALFORMED_EXECUTION_ROW" if malformed else "e.01"
    proto.execution.time = "20261214 12:00:00 UTC"
    proto.execution.acctNumber = "DU1"
    proto.execution.exchange = "SMART"
    proto.execution.side = "BOT"
    proto.execution.shares = "1"
    proto.execution.price = float("nan") if malformed else 10.5
    proto.execution.permId = 12
    proto.execution.clientId = 4
    proto.execution.cumQty = "1"
    proto.execution.avgPrice = 10.5
    proto.execution.orderRef = "ref"
    decoder.processProtoBuf(11, proto.SerializeToString())


def dispatch_execution_end(decoder):
    if hasattr(decoder, "interpret"):
        decoder.interpret(["55", "1"])
        return
    proto = decoder._protoDispatch[55].protoClass()
    proto.reqId = 1
    decoder.processProtoBuf(55, proto.SerializeToString())


@pytest.mark.parametrize(
    ("message_id", "fields"),
    [
        (11, ["11", "1", "PRIVATE_MALFORMED_EXECUTION_ROW"]),
        (59, ["59", "1", "e.01", "PRIVATE_MALFORMED_COMMISSION", "USD", "0", "0", "0"]),
    ],
)
async def test_malformed_persistent_execution_callback_invalidates_fill_reads(message_id, fields, caplog):
    client, broker, guard = make_client()
    decoder = broker.client.decoder
    proto = decoder._protoDispatch[message_id].protoClass()
    if message_id == 11:
        proto.reqId = 1
        proto.execution.execId = fields[-1]
    else:
        proto.execId = fields[3]
        proto.currency = "USD"
    decoder.processProtoBuf(message_id, proto.SerializeToString())

    with pytest.raises(TradingConnectionError, match="execution cache is invalid"):
        await client.fills()
    assert "PRIVATE_MALFORMED" not in caplog.text
    guard.restore()


async def test_malformed_primary_execution_invalidates_isolated_snapshot(caplog):
    client, broker, guard = make_client()
    decoder = broker.client.decoder
    proto = decoder._protoDispatch[11].protoClass()
    proto.reqId = 1
    proto.execution.execId = "PRIVATE_MALFORMED_EXECUTION_ROW"
    decoder.processProtoBuf(11, proto.SerializeToString())

    with pytest.raises(TradingConnectionError, match="execution cache is invalid"):
        await client.request_execution_snapshot(account="DU1")
    assert "PRIVATE_MALFORMED" not in caplog.text
    assert decoder._protoDispatch[11] is guard.protobuf_guard.guards[11]
    guard.restore()


async def test_valid_then_malformed_execution_before_end_rejects_cached_rows(caplog):
    client, broker, guard = make_client()
    decoder = broker.client.decoder

    dispatch_execution(decoder)
    assert len(broker.fills()) == 1

    dispatch_execution(decoder, malformed=True)
    dispatch_execution_end(decoder)

    with pytest.raises(TradingConnectionError, match="execution cache is invalid"):
        await client.fills()
    assert "PRIVATE_MALFORMED_EXECUTION_ROW" not in caplog.text
    guard.restore()


async def test_primary_execution_cache_is_rechecked_after_isolated_observation(monkeypatch, caplog):
    client, broker, guard = make_client()
    client._connected_host = "localhost"
    client._connected_port = 7497
    client._connected_mode = "paper"

    async def observe(**_kwargs):
        proto = broker.client.decoder._protoDispatch[11].protoClass()
        proto.reqId = 1
        proto.execution.execId = "PRIVATE_MALFORMED_EXECUTION_ROW"
        broker.client.decoder.processProtoBuf(11, proto.SerializeToString())
        return object(), False

    monkeypatch.setattr("app.services.ib_client.observe_isolated_executions", observe)
    with pytest.raises(TradingConnectionError, match="execution cache is invalid"):
        await client.request_execution_snapshot(account="DU1")
    assert "PRIVATE_MALFORMED" not in caplog.text
    guard.restore()


def test_restore_preserves_callbacks_replaced_by_another_owner():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    guard = RiskExecutionCacheDecoderGuard(client, broker, generation=1)

    def replacement(fields):
        return None

    decoder = broker.client.decoder
    original = decoder._protoDispatch[11]
    replacement = type(original)(original.protoClass, replacement)
    decoder._protoDispatch[11] = replacement
    guard.restore()

    assert decoder._protoDispatch[11] is replacement
    assert decoder._protoDispatch[59] is guard.protobuf_guard.originals[59]


@pytest.mark.parametrize("req_id", [-1, 0, None], ids=["live-minus-one", "zero", "unset"])
async def test_live_fill_without_a_request_id_keeps_the_cache_healthy(req_id):
    """TWS sends fills of live orders with reqId -1 or no reqId at all."""
    client, broker, guard = make_client()
    decoder = broker.client.decoder
    proto = decoder._protoDispatch[11].protoClass()
    if req_id is not None:
        proto.reqId = req_id
    proto.contract.conId = 123
    proto.contract.symbol = "ABC"
    proto.contract.secType = "STK"
    proto.contract.exchange = "SMART"
    proto.contract.currency = "USD"
    proto.execution.orderId = 10
    proto.execution.execId = "e.live"
    proto.execution.time = "20261214 12:00:00 UTC"
    proto.execution.acctNumber = "DU1"
    proto.execution.exchange = "SMART"
    proto.execution.side = "BOT"
    proto.execution.shares = "1"
    proto.execution.price = 10.5
    proto.execution.permId = 12
    proto.execution.clientId = 4
    proto.execution.cumQty = "1"
    proto.execution.avgPrice = 10.5
    decoder.processProtoBuf(11, proto.SerializeToString())

    assert guard.failed is False
    guard.require_healthy(1)
    assert [fill.execution.execId for fill in broker.fills()] == ["e.live"]
    assert [fill.execution.execId for fill in await client.fills()] == ["e.live"]
    guard.restore()
