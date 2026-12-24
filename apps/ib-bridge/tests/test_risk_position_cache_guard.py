import pytest
from ib_async import IB

from app.core.config import Settings
from app.core.errors import TradingConnectionError
from app.services.ib_client import IBGatewayClient
from app.services.risk_position_cache_guard import RiskPositionCacheDecoderGuard


@pytest.mark.parametrize(("message_id", "method"), [(7, "portfolio"), (61, "positions")])
async def test_malformed_persistent_risk_callback_invalidates_cached_snapshot(message_id, method, caplog):
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    broker.isConnected = lambda: True
    client._ib = broker
    client._session_generation = 1
    client.is_connected = lambda: True

    async def connected():
        return None

    client.ensure_connected = connected
    guard = RiskPositionCacheDecoderGuard(client, broker, generation=1)
    client._risk_position_cache_guard = guard
    decoder = broker.client.decoder
    original = guard.protobuf_guard.originals[message_id]
    proto = decoder._protoDispatch[message_id].protoClass()
    if message_id == 7:
        proto.contract.secType = "STK"
        proto.accountName = "PRIVATE_MALFORMED_POSITION_ROW"
    else:
        proto.account = "DU123"
        proto.contract.secType = "STK"
        proto.position = "PRIVATE_MALFORMED_POSITION_ROW"
    decoder.processProtoBuf(message_id, proto.SerializeToString())

    with pytest.raises(TradingConnectionError, match="position cache is invalid"):
        await getattr(client, method)()
    assert "PRIVATE_MALFORMED" not in caplog.text
    guard.restore()
    assert decoder._protoDispatch[message_id] is original


def test_restore_preserves_callbacks_replaced_by_another_owner():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    guard = RiskPositionCacheDecoderGuard(client, broker, generation=1)
    decoder = broker.client.decoder
    original = decoder._protoDispatch[61]
    replacement = type(original)(original.protoClass, lambda _proto: None)
    decoder._protoDispatch[61] = replacement

    guard.restore()

    assert decoder._protoDispatch[61] is replacement
    assert decoder._protoDispatch[7] is guard.protobuf_guard.originals[7]
