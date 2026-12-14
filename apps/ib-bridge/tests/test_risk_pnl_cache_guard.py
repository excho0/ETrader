import pytest
from ib_async import IB

from app.core.config import Settings
from app.core.errors import TradingConnectionError
from app.services.ib_client import IBGatewayClient
from app.services.risk_open_order_cache_guard import RiskOpenOrderCacheDecoderGuard
from app.services.risk_pnl_cache_guard import RiskPnLCacheDecoderGuard


def make_client():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    broker.isConnected = lambda: True
    client._ib = broker
    client._session_generation = 1
    client.is_connected = lambda: True

    async def connected():
        return None

    client.ensure_connected = connected
    order_guard = RiskOpenOrderCacheDecoderGuard(client, broker, generation=1)
    pnl_guard = RiskPnLCacheDecoderGuard(client, broker, generation=1)
    client._risk_open_order_cache_guard = order_guard
    client._risk_pnl_cache_guard = pnl_guard
    return client, broker, order_guard, pnl_guard


@pytest.mark.parametrize("message_id", [94, 95])
async def test_malformed_pnl_callback_invalidates_cached_observations_without_logging(message_id, caplog):
    client, broker, order_guard, pnl_guard = make_client()
    fields = (["94", "1", "101", "PRIVATE_PNL_CANARY", "2", "3"] if message_id == 94 else
              ["95", "1", "101", "42", "PRIVATE_PNL_CANARY", "2", "3", "4", "5"])

    broker.client.decoder.interpret(fields)

    with pytest.raises(TradingConnectionError, match="P&L cache is invalid"):
        await client.pnl_subscriptions()
    with pytest.raises(TradingConnectionError, match="P&L cache is invalid"):
        await client.account_pnl(account="DU123")
    assert "PRIVATE_PNL_CANARY" not in caplog.text
    pnl_guard.restore()
    order_guard.restore()
    assert broker.client.decoder.logger is order_guard.original_logger
    assert broker.client.decoder.interpret is order_guard.original_interpret


async def test_valid_pnl_callbacks_do_not_poison_observation_guard():
    client, broker, order_guard, pnl_guard = make_client()
    broker.client.decoder.interpret(["94", "1", "101", "1.25", "2.5", "3.75"])
    pnl_guard.require_healthy(1)
    pnl_guard.restore()
    order_guard.restore()


async def test_order_and_pnl_decoder_guards_can_wrap_each_other_without_false_failure():
    client, broker, order_guard, pnl_guard = make_client()

    assert order_guard.intact()
    assert pnl_guard.intact()
    order_guard.require_healthy(1)
    pnl_guard.require_healthy(1)
    assert await client.open_trades() == []
    assert await client.open_orders() == []

    order_guard.restore()
    pnl_guard.restore()


def test_restore_preserves_decoder_hooks_replaced_by_another_owner():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    guard = RiskPnLCacheDecoderGuard(client, broker, generation=1)

    def replacement(_fields):
        return None

    replacement_logger = object()
    broker.client.decoder.interpret = replacement
    broker.client.decoder.logger = replacement_logger
    guard.restore()

    assert broker.client.decoder.interpret is replacement
    assert broker.client.decoder.logger is replacement_logger
