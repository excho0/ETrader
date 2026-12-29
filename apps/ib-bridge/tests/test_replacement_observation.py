from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import OrderReplaceRequest
from app.services.risk.replacement_observation import observe_replacement
from app.services.trading import TradingService


def trade():
    return NS(order=NS(orderId=12, clientId=4, account="DU_TEST", permId=99, action="BUY",
                       orderType="LMT", tif="DAY", totalQuantity=10, lmtPrice=20),
              contract=NS(conId=42, secType="STK"),
              orderStatus=NS(orderId=12, clientId=4, permId=99, status="Submitted", filled=3, remaining=7))


def test_observes_increase_without_authorizing():
    result = observe_replacement([trade()], "DU_TEST", 4,
                                 OrderReplaceRequest(order_id="12", quantity=15, limit_price=21))
    assert result.quantity_increased
    assert result.proposed_quantity == 15
    assert result.proposed_price == 21
    assert result.authorizes_execution is False


@pytest.mark.parametrize("change", ["account", "client", "duplicate", "fill", "status", "contract", "price", "filled"])
def test_rejects_ambiguous_or_inconsistent_observations(change):
    row = trade()
    rows = [row]
    kwargs = {}
    if change == "account":
        row.order.account = "OTHER"
    elif change == "client":
        row.order.clientId = 5
    elif change == "duplicate":
        rows.append(trade())
    elif change == "fill":
        row.orderStatus.remaining = 8
    elif change == "status":
        row.orderStatus.status = "PendingCancel"
    elif change == "contract":
        row.contract.secType = "BAG"
    elif change == "price":
        kwargs["stop_price"] = 25
    else:
        kwargs["quantity"] = 3
    with pytest.raises(TradingValidationError):
        observe_replacement(rows, "DU_TEST", 4, OrderReplaceRequest(order_id="12", **kwargs))


@pytest.mark.asyncio
async def test_service_rechecks_session_and_never_executes():
    service = TradingService(Settings(_env_file=None, env="test", ib_client_id=4))
    service._capture_risk_accounts = AsyncMock(return_value=(1, ["DU_TEST"]))
    service._verify_risk_session = AsyncMock(side_effect=TradingValidationError("session changed"))
    service._client.risk_open_trades = AsyncMock(return_value=[trade()])
    with pytest.raises(TradingValidationError, match="session changed"):
        await service.preview_replacement(OrderReplaceRequest(order_id="12"))
    with pytest.raises(TradingValidationError, match="replacement is blocked"):
        await service.replace_order(OrderReplaceRequest(order_id="12"))


@pytest.mark.parametrize(("field", "value"), [
    ("ocaGroup", "group"), ("parentId", 1), ("parentPermId", 2),
    ("conditions", [object()]), ("algoStrategy", "Adaptive"),
    ("outsideRth", True), ("goodTillDate", "20261231 16:00:00"),
    ("whatIf", True), ("cashQty", 100), ("triggerMethod", 2),
    ("smartComboRoutingParams", [object()]), ("deactivate", True),
])
def test_rejects_unrepresented_order_features(field, value):
    row = trade()
    setattr(row.order, field, value)
    with pytest.raises(TradingValidationError):
        observe_replacement([row], "DU_TEST", 4, OrderReplaceRequest(order_id="12"))


def test_accepts_default_ib_order_features():
    from ib_async import LimitOrder
    row = trade()
    row.order = LimitOrder("BUY", 10, 20, orderId=12, clientId=4, permId=99,
                           account="DU_TEST", tif="DAY")
    result = observe_replacement([row], "DU_TEST", 4, OrderReplaceRequest(order_id="12"))
    assert result.proposed_quantity == 10 and not result.authorizes_execution


def test_remaining_price_quantity_accounts_for_partial_fills():
    result = observe_replacement([trade()], "DU_TEST", 4,
        OrderReplaceRequest(order_id="12", quantity=8, limit_price=30))
    assert not result.quantity_increased
    assert result.original_remaining_price_quantity == 140
    assert result.proposed_remaining_price_quantity == 150
    assert result.remaining_price_quantity_increased
    assert not result.authorizes_execution


def test_remaining_price_quantity_can_decrease_without_quantity_change():
    result = observe_replacement([trade()], "DU_TEST", 4,
        OrderReplaceRequest(order_id="12", limit_price=19))
    assert result.proposed_remaining_price_quantity == 133
    assert not result.remaining_price_quantity_increased


def test_rejects_out_of_range_proposed_price():
    with pytest.raises(TradingValidationError, match="supported range"):
        observe_replacement([trade()], "DU_TEST", 4,
            OrderReplaceRequest(order_id="12", limit_price=1e200))
