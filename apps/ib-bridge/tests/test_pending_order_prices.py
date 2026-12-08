from types import SimpleNamespace

import pytest
from ib_async import Contract, Order, OrderStatus, Trade

from app.services.trading import TradingService


@pytest.mark.parametrize(('kind', 'limit', 'aux', 'expected'), [
    ('LMT', 100, 999, [100]), ('STP', 999, 100, [100]), ('STP LMT', 100, 110, [100, 110]),
    ('STP LMT', 100, 0, []), ('TRAIL', 100, 2, []), ('MKT', 100, 10, []), ('', 100, 10, []),
])
def test_only_type_appropriate_prices_are_used(kind, limit, aux, expected):
    assert TradingService._pending_order_prices(Order(orderType=kind, lmtPrice=limit, auxPrice=aux)) == expected


@pytest.mark.parametrize(('kind', 'limit', 'aux', 'valued'), [
    ('LMT', 100, 999, True), ('STP', 999, 100, True), ('STP LMT', 100, 110, True),
    ('STP LMT', 100, 0, False), ('TRAIL', 100, 2, False), ('MKT', 100, 10, False),
])
def test_other_contract_never_uses_mark_to_price_unsupported_order(kind, limit, aux, valued):
    contract = Contract(conId=999, secType='STK', currency='USD')
    order = Order(account='DU1', action='BUY', totalQuantity=2, orderType=kind, lmtPrice=limit, auxPrice=aux)
    trade = Trade(contract=contract, order=order, orderStatus=OrderStatus(remaining=2))
    summary = [SimpleNamespace(account='DU1', tag='NetLiquidation', currency='USD', value='10000')]
    portfolio = [SimpleNamespace(account='DU1', contract=contract, marketPrice=150)]
    amount, missing = TradingService._estimate_other_pending_orders([trade], portfolio, summary, 'DU1', 'USD')
    assert missing == (0 if valued else 1)
    assert amount == (300 if valued else 0)


def test_cross_currency_other_order_is_not_valued_using_cached_fx():
    contract = Contract(conId=999, secType='STK', currency='EUR')
    trade = Trade(contract=contract, order=Order(account='DU1', action='BUY', totalQuantity=2,
                  orderType='LMT', lmtPrice=100), orderStatus=OrderStatus(remaining=2))
    summary = [SimpleNamespace(account='DU1', tag='NetLiquidation', currency='USD', value='10000'),
               SimpleNamespace(account='DU1', tag='ExchangeRate', currency='EUR', value='1.1')]
    assert TradingService._estimate_other_pending_orders([trade], [], summary, 'DU1', 'USD') == (0, 1)
