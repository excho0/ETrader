from types import SimpleNamespace

import pytest
from ib_async import Contract, Order, OrderStatus, Trade

from app.services.trading import TradingService


def row(tag, value, currency, account='DU123'):
    return SimpleNamespace(tag=tag, value=str(value), currency=currency, account=account)


def trade(con_id=2, sec_type='STK', currency='USD', symbol='ABC', limit=100, total=5, remaining=0, multiplier=''):
    return Trade(contract=Contract(conId=con_id, secType=sec_type, symbol=symbol, currency=currency, multiplier=multiplier),
                 order=Order(action='BUY', totalQuantity=total, lmtPrice=limit, account='DU123', orderType='LMT'),
                 orderStatus=OrderStatus(status='PendingSubmit', remaining=remaining))


def summary():
    return [row('NetLiquidation', 100000, 'ILS'), row('ExchangeRate', 3.3, 'USD', 'All')]


def test_other_contract_orders_use_quantity_price_mark_and_base_currency():
    stock = trade(currency="ILS", limit=100, total=5, remaining=0)
    forex = trade(con_id=3, sec_type="CASH", symbol="EUR", currency="ILS", limit=2, total=10, remaining=3)
    portfolio = [SimpleNamespace(account='DU123', contract=stock.contract, marketPrice=120)]
    amount, missing = TradingService._estimate_other_pending_orders([stock, forex], portfolio, summary(), 'DU123', 'ILS')
    assert amount == pytest.approx(5 * 120 + 3 * 2)
    assert missing == 0


@pytest.mark.parametrize('candidate', [trade(sec_type='FUT'), trade(multiplier='100'), trade(currency='EUR'),
                                      trade(limit=float('nan')), trade(total=float('nan')), trade(total=1, remaining=2),
                                      trade(con_id=0)])
def test_unsupported_or_incomplete_orders_are_not_treated_as_zero(candidate):
    amount, missing = TradingService._estimate_other_pending_orders([candidate], [], summary(), 'DU123', 'ILS')
    assert amount == 0 and missing == 1


def test_ambiguous_mark_or_account_cannot_produce_valuation():
    item = trade()
    mark = SimpleNamespace(account='DU123', contract=item.contract, marketPrice=120)
    assert TradingService._estimate_other_pending_orders([item], [mark, mark], summary(), 'DU123', 'ILS') == (0, 1)
    rows = summary() + [row('NetLiquidation', 500, 'ILS', 'DU999')]
    assert TradingService._estimate_other_pending_orders([item], [], rows, 'DU123', 'ILS') == (0, 1)
