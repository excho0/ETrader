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
    original = guard.originals[message_id]

    broker.client.decoder.interpret([str(message_id), "1", "PRIVATE_MALFORMED_POSITION_ROW"])

    with pytest.raises(TradingConnectionError, match="position cache is invalid"):
        await getattr(client, method)()
    assert "PRIVATE_MALFORMED" not in caplog.text
    guard.restore()
    assert broker.client.decoder.handlers[message_id] is original


def test_restore_preserves_callbacks_replaced_by_another_owner():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    guard = RiskPositionCacheDecoderGuard(client, broker, generation=1)
    def replacement(fields):
        return None
    broker.client.decoder.handlers[61] = replacement

    guard.restore()

    assert broker.client.decoder.handlers[61] is replacement
    assert broker.client.decoder.handlers[7] is guard.originals[7]
