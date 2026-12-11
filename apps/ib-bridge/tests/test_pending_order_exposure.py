from types import SimpleNamespace
from datetime import UTC, datetime

import pytest
from ib_async import Contract, Order, OrderStatus, Position, Trade

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def open_order(action='BUY', total=10, remaining=0):
    return Trade(contract=Contract(conId=123, symbol='ABC'), order=Order(action=action, totalQuantity=total, account='DU123', orderType='LMT'),
                 orderStatus=OrderStatus(status='PendingSubmit', remaining=remaining))


async def exposure_for(*, positions=None, orders=None, managed_accounts=None, portfolio_rows=None):
    service = TradingService(Settings(env='test'))
    async def accounts(): return ['DU123'] if managed_accounts is None else managed_accounts
    async def qualify(_): return Contract(conId=123, symbol='ABC')
    async def positions_fn(): return positions or []
    async def trades(): return orders or []
    async def summary(): return [SimpleNamespace(account="DU123", tag="NetLiquidation", currency="USD", value="10000")]
    async def observed_summary(*, account): return await summary(), datetime.now(UTC)
    async def portfolio(): return portfolio_rows or []
    service._client = SimpleNamespace(account_summary=summary, observe_account_summary=observed_summary, portfolio=portfolio, managed_accounts=accounts, qualify_contract=qualify, positions=positions_fn, risk_open_trades=trades, _session_generation=1, is_connected=lambda: True, ib=object())
    return await service.get_symbol_exposure(symbol='ABC', exchange='SMART', currency='USD', primary_exchange=None)


async def test_pending_submit_zero_remaining_uses_full_quantity_and_partial_fills_use_remaining():
    result = await exposure_for(orders=[open_order(total=10, remaining=0), open_order(action='SELL', total=8, remaining=3)])
    assert result.open_buy_quantity == 10 and result.open_sell_quantity == 3 and result.open_order_count == 2


async def test_order_visibility_notice_limits_the_estimate_scope():
    result = await exposure_for()
    assert 'not complete order visibility' in result.order_visibility_notice
    assert 'execution bounds' in result.order_visibility_notice
    assert 'daily exposure' in result.order_visibility_notice
    assert 'LIVE readiness' in result.order_visibility_notice


@pytest.mark.parametrize('order', [open_order(total=float('nan')), open_order(total=-1),
                                   open_order(action='UNKNOWN'), open_order(total=3, remaining=4)])
async def test_invalid_pending_order_quantity_or_side_fails_closed(order):
    with pytest.raises(TradingValidationError, match='Cannot assess exposure'):
        await exposure_for(orders=[order])


async def test_invalid_position_quantity_fails_closed():
    bad = Position(account='DU123', contract=Contract(conId=123), position=float('nan'), avgCost=1)
    with pytest.raises(TradingValidationError, match='position quantity is invalid'):
        await exposure_for(positions=[bad])


async def test_invalid_quantity_in_other_contract_fails_closed():
    bad = Position(account='DU123', contract=Contract(conId=999, secType='STK'), position=float('nan'), avgCost=1)
    with pytest.raises(TradingValidationError, match='position quantity is invalid'):
        await exposure_for(positions=[bad])


@pytest.mark.parametrize(('sec_type', 'multiplier', 'quantity', 'expected'), [
    ('STK', '', 2, 0), ('CASH', '1', 2, 1), ('CASH', '', -2, 1), ('CASH', '', 0, 0), ('FUT', '50', 2, 1),
    ('OPT', '100', -1, 1), ('', '', 2, 1), ('STK', '100', 2, 1), ('FUT', '50', 0, 0),
])
async def test_unmodeled_positions_are_reported(sec_type, multiplier, quantity, expected):
    position = Position(account='DU123', contract=Contract(conId=999, secType=sec_type, multiplier=multiplier),
                        position=quantity, avgCost=1)
    result = await exposure_for(positions=[position])
    assert result.unmodeled_position_count == expected


@pytest.mark.parametrize('con_id', [123, 999])
@pytest.mark.parametrize('account', ['', ' '])
async def test_position_without_account_fails_closed(con_id, account):
    position = Position(account=account, contract=Contract(conId=con_id), position=4, avgCost=1)
    with pytest.raises(TradingValidationError, match='position has no account identity'):
        await exposure_for(positions=[position])


@pytest.mark.parametrize('account', ['', ' '])
async def test_exposure_requires_nonempty_managed_account(account):
    with pytest.raises(TradingValidationError, match='exactly one managed account'):
        await exposure_for(managed_accounts=[account])


async def test_order_price_fields_ignore_sentinels_and_other_contracts():
    high = open_order(total=2, remaining=2)
    high.order.lmtPrice = 1000
    high.order.auxPrice = 200
    unknown = open_order(action='SELL', total=1, remaining=1)
    unknown.order.lmtPrice = float('nan')
    unknown.order.auxPrice = 1.7976931348623157e308
    unrelated = open_order(total=1, remaining=1)
    unrelated.contract.conId = 999
    unrelated.order.lmtPrice = 9999
    result = await exposure_for(orders=[high, unknown, unrelated])
    assert result.highest_known_open_order_price == 1000
    assert result.open_orders_without_known_price == 1


async def test_other_contract_orders_are_reported_and_other_accounts_ignored():
    other = open_order(total=2, remaining=0)
    other.contract = Contract(conId=999, secType='STK', currency='USD')
    other.order.lmtPrice = 100
    foreign = open_order(total=100, remaining=0)
    foreign.contract = Contract(conId=998, secType='STK', currency='USD')
    foreign.order.account = 'DU999'
    foreign.order.lmtPrice = 1000
    result = await exposure_for(orders=[other, foreign])
    assert result.other_open_order_count == 1
    assert result.other_open_orders_unvalued == 0
    assert result.other_open_order_base_currency == 'USD'
    assert result.other_open_order_estimated_base_notional == 200


@pytest.mark.parametrize(('order_type', 'limit', 'aux', 'priced'), [
    ('LMT', 100, 999, True), ('STP', 999, 100, True), ('STP LMT', 100, 110, True),
    ('STP LMT', 100, 0, False), ('TRAIL', 100, 2, False), ('MKT', 100, 10, False),
    ('', 100, 10, False),
])
@pytest.mark.parametrize('other_contract', [False, True])
async def test_pending_order_price_requires_supported_type_and_fields(order_type, limit, aux, priced, other_contract):
    trade = open_order(total=2, remaining=2)
    trade.order.orderType, trade.order.lmtPrice, trade.order.auxPrice = order_type, limit, aux
    if other_contract:
        trade.contract = Contract(conId=999, secType='STK', currency='USD')
    portfolio_rows = [SimpleNamespace(account='DU123', contract=trade.contract, marketPrice=100)] if other_contract else []
    result = await exposure_for(orders=[trade], portfolio_rows=portfolio_rows)
    if other_contract:
        assert result.other_open_orders_unvalued == (0 if priced else 1)
    else:
        assert result.open_orders_without_known_price == (0 if priced else 1)
        if priced and order_type in {'LMT', 'STP'}:
            assert result.highest_known_open_order_price == 100
        if priced and order_type == 'STP LMT':
            assert result.highest_known_open_order_price == 110


@pytest.mark.parametrize('contract_id', [123, 999])
async def test_existing_fx_position_is_unmodeled_for_same_or_other_contract(contract_id):
    fx = Position(account='DU123', contract=Contract(conId=contract_id, secType='CASH', multiplier='1'),
                  position=20, avgCost=1)
    result = await exposure_for(positions=[fx])
    assert result.unmodeled_position_count == 1


@pytest.mark.parametrize('rate_account', ['DU123', 'All'])
def test_cross_currency_pending_order_is_unvalued_even_with_cached_rate(rate_account):
    trade = open_order(total=2, remaining=2)
    trade.contract = Contract(conId=999, secType='STK', currency='EUR')
    trade.order.lmtPrice = 100
    summary = [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='USD', value='10000'),
               SimpleNamespace(account=rate_account, tag='ExchangeRate', currency='EUR', value='0.01')]
    amount, unvalued = TradingService._estimate_other_pending_orders([trade], [], summary, 'DU123', 'USD')
    assert amount == 0 and unvalued == 1


async def test_cross_currency_pending_stock_uses_live_quote(monkeypatch):
    trade = open_order(total=2, remaining=2)
    trade.contract = Contract(conId=999, secType='STK', currency='EUR')
    trade.order.lmtPrice = 100
    async def live_quote(_client, *, account, from_currency, to_currency):
        assert (account, from_currency, to_currency) == ('DU123', 'EUR', 'USD')
        now = datetime.now(UTC)
        return SimpleNamespace(session_generation=1, from_currency='EUR', estimated_conversion_rate=1.1,
                               con_id=456, bid_received_at=now, ask_received_at=now, inverse=False)
    monkeypatch.setattr('app.services.trading.observe_fx_quote', live_quote)
    result = await exposure_for(orders=[trade])
    assert result.other_open_order_estimated_base_notional == pytest.approx(220)
    assert result.other_open_orders_unvalued == 0
    assert len(result.other_open_order_fx_quotes) == 1
    assert result.other_open_order_fx_quotes[0].currency == 'EUR'
    assert result.other_open_order_fx_quotes[0].authorizes_execution is False


async def test_cross_currency_pending_stock_stays_unvalued_when_live_quote_fails(monkeypatch):
    trade = open_order(total=2, remaining=2)
    trade.contract = Contract(conId=999, secType='STK', currency='EUR')
    trade.order.lmtPrice = 100
    async def unavailable(*_args, **_kwargs):
        raise TradingValidationError('No live quote')
    monkeypatch.setattr('app.services.trading.observe_fx_quote', unavailable)
    result = await exposure_for(orders=[trade])
    assert result.other_open_order_estimated_base_notional == 0
    assert result.other_open_orders_unvalued == 1


async def test_cross_currency_pending_stock_stays_unvalued_when_quote_ages_during_scan(monkeypatch):
    trade = open_order(total=2, remaining=2)
    trade.contract = Contract(conId=999, secType='STK', currency='EUR')
    trade.order.lmtPrice = 100
    old = datetime(2020, 1, 1, tzinfo=UTC)
    async def aged_quote(*_args, **_kwargs):
        return SimpleNamespace(session_generation=1, from_currency='EUR', estimated_conversion_rate=1.1,
                               con_id=456, bid_received_at=old, ask_received_at=old, inverse=False)
    monkeypatch.setattr('app.services.trading.observe_fx_quote', aged_quote)
    result = await exposure_for(orders=[trade])
    assert result.other_open_order_estimated_base_notional == 0
    assert result.other_open_orders_unvalued == 1
    assert result.other_open_order_fx_quotes == []


def forex_order(*, symbol='EUR', currency='USD', total=0, cash_quantity=0, remaining=0,
                price=None, con_id=999):
    contract = Contract(conId=con_id, symbol=symbol, secType='CASH', currency=currency, multiplier='1')
    order = Order(action='BUY', totalQuantity=total, account='DU123', orderType='LMT', cashQty=cash_quantity)
    if price is not None:
        order.lmtPrice = price
    return Trade(contract=contract, order=order,
                 orderStatus=OrderStatus(status='Submitted', remaining=remaining))


def test_pending_forex_total_quantity_uses_first_pair_currency_and_quote_price():
    trade = forex_order(symbol='EUR', currency='USD', total=100, remaining=100, price=1.2)
    amount, unvalued = TradingService._estimate_other_pending_orders(
        [trade], [], [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='USD')],
        'DU123', 'USD')
    assert amount == pytest.approx(120)
    assert unvalued == 0


def test_pending_forex_cash_quantity_uses_second_pair_currency_without_prorating():
    trade = forex_order(symbol='EUR', currency='USD', cash_quantity=250, remaining=0)
    amount, unvalued = TradingService._estimate_other_pending_orders(
        [trade], [], [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='USD')],
        'DU123', 'USD')
    assert amount == pytest.approx(250)
    assert unvalued == 0


def test_pending_forex_cash_quantity_converts_quote_currency_to_account_base():
    trade = forex_order(symbol='EUR', currency='GBP', cash_quantity=200)
    amount, unvalued = TradingService._estimate_other_pending_orders(
        [trade], [], [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='USD')],
        'DU123', 'USD', {'GBP': 1.25})
    assert amount == pytest.approx(250)
    assert unvalued == 0


def test_pending_forex_cash_quantity_fails_closed_without_fx_conversion():
    trade = forex_order(symbol='EUR', currency='GBP', cash_quantity=200)
    amount, unvalued = TradingService._estimate_other_pending_orders(
        [trade], [], [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='USD')],
        'DU123', 'USD')
    assert amount == 0
    assert unvalued == 1


async def test_cross_currency_pending_forex_cash_quantity_uses_live_quote(monkeypatch):
    trade = forex_order(symbol='EUR', currency='GBP', cash_quantity=200)
    async def live_quote(_client, *, account, from_currency, to_currency):
        assert (account, from_currency, to_currency) == ('DU123', 'GBP', 'USD')
        now = datetime.now(UTC)
        return SimpleNamespace(session_generation=1, from_currency='GBP', estimated_conversion_rate=1.25,
                               con_id=456, bid_received_at=now, ask_received_at=now, inverse=False)
    monkeypatch.setattr('app.services.trading.observe_fx_quote', live_quote)
    result = await exposure_for(orders=[trade])
    assert result.other_open_order_estimated_base_notional == pytest.approx(250)
    assert result.other_open_orders_unvalued == 0
    assert len(result.other_open_order_fx_quotes) == 1
    assert result.other_open_order_fx_quotes[0].currency == 'GBP'
    assert result.other_open_order_fx_quotes[0].authorizes_execution is False


@pytest.mark.parametrize('trade', [
    forex_order(symbol='EUR', currency='EUR', total=100, remaining=100),
    forex_order(symbol='EUR', currency='USD', total=100, cash_quantity=200, remaining=100, price=1.2),
])
def test_ambiguous_pending_forex_contract_or_quantity_fails_closed(trade):
    amount, unvalued = TradingService._estimate_other_pending_orders(
        [trade], [], [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='USD')],
        'DU123', 'USD', {'USD': 1})
    assert amount == 0
    assert unvalued == 1
