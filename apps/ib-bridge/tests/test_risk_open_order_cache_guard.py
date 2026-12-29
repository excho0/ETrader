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
    decoder = broker.client.decoder
    proto = decoder._protoDispatch[5].protoClass()
    proto.contract.symbol = "PRIVATE_MALFORMED_OPEN_ORDER_ROW"
    decoder.processProtoBuf(5, proto.SerializeToString())

    with pytest.raises(TradingConnectionError, match="open-order cache is invalid"):
        await getattr(client, method)()
    assert "PRIVATE_MALFORMED" not in caplog.text
    guard.restore()


@pytest.mark.parametrize("message_id", [3, 5])
async def test_malformed_order_status_or_open_order_invalidates_cache_reads(message_id, caplog):
    client, broker, guard = make_client()
    decoder = broker.client.decoder
    proto = decoder._protoDispatch[message_id].protoClass()
    if message_id == 3:
        proto.orderId = 1
        proto.status = "PRIVATE_MALFORMED_ORDER_STATUS_ROW"
    else:
        proto.contract.symbol = "PRIVATE_MALFORMED_OPEN_ORDER_ROW"
    decoder.processProtoBuf(message_id, proto.SerializeToString())

    with pytest.raises(TradingConnectionError, match="open-order cache is invalid"):
        await client.open_trades()
    assert "PRIVATE_MALFORMED" not in caplog.text
    guard.restore()


async def test_malformed_open_order_invalidates_snapshot_even_when_end_follows(caplog):
    client, broker, guard = make_client()
    decoder = broker.client.decoder

    async def request():
        proto = decoder._protoDispatch[5].protoClass()
        proto.contract.symbol = "PRIVATE_MALFORMED_OPEN_ORDER_ROW"
        decoder.processProtoBuf(5, proto.SerializeToString())
        return []

    broker.reqAllOpenOrdersAsync = request

    with pytest.raises(TradingValidationError, match="order snapshot failed; reconnect"):
        await client.risk_open_trades()
    assert "PRIVATE_MALFORMED" not in caplog.text
    assert decoder._protoDispatch[5] is guard.protobuf_guard.guards[5]
    guard.restore()
    assert decoder.logger is guard.protobuf_guard.original_logger


def test_restore_preserves_callbacks_replaced_by_another_owner():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    guard = RiskOpenOrderCacheDecoderGuard(client, broker, generation=1)

    decoder = broker.client.decoder
    original = decoder._protoDispatch[5]
    replacement = type(original)(original.protoClass, lambda _proto: None)
    decoder._protoDispatch[5] = replacement
    guard.restore()

    assert decoder._protoDispatch[5] is replacement


def test_restore_preserves_decoder_hooks_replaced_by_another_owner():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    guard = RiskOpenOrderCacheDecoderGuard(client, broker, generation=1)

    decoder = broker.client.decoder
    original = decoder._protoDispatch[5]
    replacement_dispatch = type(original)(original.protoClass, lambda _proto: None)
    decoder._protoDispatch[5] = replacement_dispatch
    replacement_logger = object()
    decoder.logger = replacement_logger
    guard.restore()

    assert decoder._protoDispatch[5] is replacement_dispatch
    assert decoder.logger is replacement_logger


@pytest.mark.parametrize("order_id", [0, -5], ids=["manual-tws-order", "auto-bound-manual-order"])
async def test_manual_tws_order_keeps_the_open_order_cache_healthy(order_id):
    """Orders placed in TWS, mobile or web have orderId 0 (or a negative ID
    when client 0 auto-binds them); ib_async keys them by permId."""
    client, broker, guard = make_client()
    decoder = broker.client.decoder

    proto = decoder._protoDispatch[5].protoClass()
    proto.contract.conId = 123
    proto.contract.symbol = "ABC"
    proto.contract.secType = "STK"
    proto.contract.exchange = "SMART"
    proto.contract.currency = "USD"
    proto.order.orderId = order_id
    proto.order.permId = 987654
    proto.order.clientId = 0
    proto.order.action = "BUY"
    proto.order.totalQuantity = "1"
    proto.order.orderType = "LMT"
    proto.order.lmtPrice = 10.0
    proto.order.account = "DU1"
    proto.orderState.status = "Submitted"
    decoder.processProtoBuf(5, proto.SerializeToString())

    status = decoder._protoDispatch[3].protoClass()
    status.orderId = order_id
    status.permId = 987654
    status.clientId = 0
    status.status = "Submitted"
    status.filled = "0"
    status.remaining = "1"
    decoder.processProtoBuf(3, status.SerializeToString())

    assert guard.failed is False
    guard.require_healthy(1)
    assert [trade.order.permId for trade in broker.openTrades()] == [987654]
    guard.restore()


@pytest.mark.parametrize("message_id", [3, 5])
async def test_order_without_order_or_perm_id_still_invalidates_the_cache(message_id):
    client, broker, guard = make_client()
    decoder = broker.client.decoder
    proto = decoder._protoDispatch[message_id].protoClass()
    if message_id == 3:
        proto.orderId = 0
        proto.status = "Submitted"
        proto.filled = "0"
        proto.remaining = "1"
    else:
        proto.contract.secType = "STK"
        proto.order.orderId = 0
        proto.order.action = "BUY"
        proto.orderState.status = "Submitted"
    decoder.processProtoBuf(message_id, proto.SerializeToString())

    assert guard.failed is True
    guard.restore()
