from types import SimpleNamespace

import pytest
from ib_async import Contract, Order, OrderStatus, Trade

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


@pytest.mark.asyncio
async def test_generic_orders_preserve_type_and_remaining_quantity():
    service = TradingService(Settings(env="test"))
    contract = Contract(secType="FUT", conId=123, symbol="ES", currency="USD", exchange="CME",
                        lastTradeDateOrContractMonth="202712", multiplier="50")
    order = Order(orderId=4, action="BUY", totalQuantity=3, orderType="LMT", lmtPrice=5000, account="DU1")
    trade = Trade(contract=contract, order=order, orderStatus=OrderStatus(status="Submitted", filled=1, remaining=2))
    async def accounts(): return ["DU1"]
    async def trades(): return [trade]
    service._client = SimpleNamespace(managed_accounts=accounts, open_trades=trades,
                                      _session_generation=1, is_connected=lambda: True)
    result = await service.get_generic_open_orders()
    assert result.orders[0].sec_type == "FUT" and result.orders[0].multiplier == "50"
    assert result.orders[0].filled_quantity == 1 and result.orders[0].remaining_quantity == 2
    assert result.orders[0].account == "DU1"
    assert "visible to this broker session" in result.notice


@pytest.mark.asyncio
async def test_generic_orders_do_not_infer_missing_account_from_single_account():
    service = TradingService(Settings(env="test"))
    trade = Trade(contract=Contract(secType="STK", conId=1), order=Order(account=""), orderStatus=OrderStatus())
    async def accounts(): return ["DU1"]
    async def trades(): return [trade]
    service._client = SimpleNamespace(managed_accounts=accounts, open_trades=trades,
                                      _session_generation=1, is_connected=lambda: True)
    result = await service.get_generic_open_orders()
    assert result.account == "DU1"
    assert result.orders[0].account is None
    assert any("attribution is unknown" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_generic_orders_reject_unassigned_orders_across_accounts():
    service = TradingService(Settings(env="test"))
    trade = Trade(contract=Contract(secType="STK", conId=1), order=Order(account=""), orderStatus=OrderStatus())
    async def accounts(): return ["DU1", "DU2"]
    async def trades(): return [trade]
    service._client = SimpleNamespace(managed_accounts=accounts, open_trades=trades,
                                      _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingValidationError, match="account-less"):
        await service.get_generic_open_orders("DU1")
