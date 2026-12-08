from types import SimpleNamespace

import pytest
from ib_async import Contract, Order, OrderStatus, Trade

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def make_service(trades):
    async def accounts(): return ['DU1']
    async def open_trades(): return trades
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(managed_accounts=accounts, open_trades=open_trades,
                                      _session_generation=1, is_connected=lambda: True)
    return service


def trade(account='DU1', quantity=3):
    contract = Contract(secType='FUT', conId=123, symbol='ES', currency='USD', exchange='CME', multiplier='50')
    order = Order(orderId=4, action='BUY', totalQuantity=quantity, orderType='LMT', lmtPrice=5000, account=account)
    return Trade(contract=contract, order=order, orderStatus=OrderStatus(status='Submitted', filled=1, remaining=2))


@pytest.mark.asyncio
async def test_open_orders_preserve_product_and_visibility_notice():
    result = await make_service([trade()]).get_generic_open_orders()
    assert result.orders[0].sec_type == 'FUT' and result.orders[0].multiplier == '50'
    assert result.orders[0].remaining_quantity == 2 and 'visible' in result.notice


@pytest.mark.asyncio
@pytest.mark.parametrize(('order', 'message'), [(trade(' '), 'account identity'), (trade(quantity=float('nan')), 'invalid quantity')])
async def test_open_orders_reject_invalid_identity_and_quantity(order, message):
    with pytest.raises(TradingValidationError, match=message):
        await make_service([order]).get_generic_open_orders()


@pytest.mark.asyncio
async def test_open_orders_reject_reconnect():
    service = make_service([])
    async def changed():
        service._client._session_generation += 1
        return []
    service._client.open_trades = changed
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_generic_open_orders()
