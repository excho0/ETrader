import pytest
from ib_async import IB

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.risk_open_order_cache_guard import RiskOpenOrderCacheDecoderGuard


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
    guard = RiskOpenOrderCacheDecoderGuard(client, broker, generation=1)
    client._risk_open_order_cache_guard = guard
    return client, broker, guard


@pytest.mark.parametrize("method", ["open_trades", "open_orders"])
async def test_malformed_persistent_open_order_callback_invalidates_cache_reads(method, caplog):
    client, broker, guard = make_client()

    broker.client.decoder.interpret(["5", "PRIVATE_MALFORMED_OPEN_ORDER_ROW"])

    with pytest.raises(TradingConnectionError, match="open-order cache is invalid"):
        await getattr(client, method)()
    assert "PRIVATE_MALFORMED" not in caplog.text
    guard.restore()


@pytest.mark.parametrize("message_id", [3, 5])
async def test_malformed_order_status_or_open_order_invalidates_cache_reads(message_id, caplog):
    client, broker, guard = make_client()
    fields = (["3", "1", "PRIVATE_MALFORMED_ORDER_STATUS_ROW"] if message_id == 3
              else ["5", "PRIVATE_MALFORMED_OPEN_ORDER_ROW"])

    broker.client.decoder.interpret(fields)

    with pytest.raises(TradingConnectionError, match="open-order cache is invalid"):
        await client.open_trades()
    assert "PRIVATE_MALFORMED" not in caplog.text
    guard.restore()


async def test_malformed_open_order_invalidates_snapshot_even_when_end_follows(caplog):
    client, broker, guard = make_client()
    decoder = broker.client.decoder

    def request():
        decoder.interpret(["5", "PRIVATE_MALFORMED_OPEN_ORDER_ROW"])
        decoder.interpret(["53", "1"])

    broker.client.reqAllOpenOrders = request

    with pytest.raises(TradingValidationError, match="order snapshot failed; reconnect"):
        await client.risk_open_trades()
    assert "PRIVATE_MALFORMED" not in caplog.text
    assert decoder.handlers[5] is guard.guards[5]
    guard.restore()
    assert decoder.logger is guard.original_logger
    assert decoder.interpret == guard.original_interpret


def test_restore_preserves_callbacks_replaced_by_another_owner():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    guard = RiskOpenOrderCacheDecoderGuard(client, broker, generation=1)

    def replacement(fields):
        return None

    broker.client.decoder.handlers[5] = replacement
    guard.restore()

    assert broker.client.decoder.handlers[5] is replacement


def test_restore_preserves_decoder_hooks_replaced_by_another_owner():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    guard = RiskOpenOrderCacheDecoderGuard(client, broker, generation=1)

    def replacement_interpret(fields):
        return None

    replacement_logger = object()
    broker.client.decoder.interpret = replacement_interpret
    broker.client.decoder.logger = replacement_logger
    guard.restore()

    assert broker.client.decoder.interpret is replacement_interpret
    assert broker.client.decoder.logger is replacement_logger
