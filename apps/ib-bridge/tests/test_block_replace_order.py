from unittest.mock import AsyncMock, Mock

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient


@pytest.mark.asyncio
async def test_replacement_never_connects_mutates_or_submits():
    client = IBGatewayClient(Settings(_env_file=None, env="test"))
    client.ensure_connected = AsyncMock()
    client._ib = Mock()

    with pytest.raises(TradingValidationError, match="Order replacement is blocked"):
        await client.replace_order(
            order_id=123, quantity=20, limit_price=50, stop_price=None, time_in_force="DAY",
            expected_binding=(1, "DU_TEST")
        )

    client.ensure_connected.assert_not_awaited()
    client._ib.openTrades.assert_not_called()
    client._ib.placeOrder.assert_not_called()
