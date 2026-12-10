"""Read-only position and order views preserve supported broker contract identity."""
from types import SimpleNamespace

import pytest
from ib_async import Contract, Order, OrderStatus, Position, Trade

from app.core.config import Settings
from app.core.instrument_types import InstrumentType
from app.services.products.capabilities import contract_capabilities
from app.services.trading import TradingService


SEC_TYPES = tuple(item.sec_type for item in contract_capabilities().products) + ("UNLISTED",)


def _service(sec_type: str) -> TradingService:
    contract = Contract(secType=sec_type, conId=123, symbol="XYZ", currency="USD", exchange="SMART",
                        localSymbol="XYZ 2701", tradingClass="XYZ", lastTradeDateOrContractMonth="202701",
                        strike=100, right="C", multiplier="100")
    position = Position("DU123", contract, 2, 10)
    trade = Trade(contract=contract,
                  order=Order(orderId=7, permId=8, clientId=1, action="BUY", orderType="LMT",
                              totalQuantity=2, lmtPrice=10, tif="DAY"),
                  orderStatus=OrderStatus(status="Submitted", filled=0, remaining=2))

    async def positions():
        return [position]

    async def open_trades():
        return [trade]

    async def ensure_connected():
        return None

    client = SimpleNamespace(_session_generation=1, connected=True, positions=positions, open_trades=open_trades,
                             ensure_connected=ensure_connected, is_connected=lambda: True)
    service = TradingService(Settings(env="test"))
    service._client = client
    service._record_position_snapshot = lambda *args, **kwargs: None
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("sec_type", SEC_TYPES)
async def test_positions_preserve_contract_type_without_false_instrument_classification(sec_type):
    response = (await _service(sec_type).get_positions())[0]

    assert response.sec_type == sec_type
    assert response.con_id == 123
    assert response.multiplier == "100"
    assert response.local_symbol == "XYZ 2701"
    assert response.trading_class == "XYZ"
    assert response.expiry == "202701"
    assert response.strike == 100
    assert response.right == "C"
    if sec_type == "STK":
        assert response.instrument_type == InstrumentType.STOCK
    elif sec_type == "CASH":
        assert response.instrument_type == InstrumentType.FOREX
    else:
        assert response.instrument_type is None


@pytest.mark.asyncio
@pytest.mark.parametrize("sec_type", SEC_TYPES)
async def test_open_orders_preserve_contract_type_without_false_instrument_classification(sec_type):
    response = (await _service(sec_type).get_open_orders())[0]

    assert response.sec_type == sec_type
    assert response.con_id == 123
    assert response.multiplier == "100"
    assert response.local_symbol == "XYZ 2701"
    assert response.trading_class == "XYZ"
    assert response.expiry == "202701"
    assert response.strike == 100
    assert response.right == "C"
    if sec_type == "STK":
        assert response.instrument_type == InstrumentType.STOCK
    elif sec_type == "CASH":
        assert response.instrument_type == InstrumentType.FOREX
    else:
        assert response.instrument_type is None
