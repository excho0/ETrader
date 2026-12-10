from types import SimpleNamespace
from datetime import UTC, datetime

import pytest
from ib_async import Contract, Order, OrderStatus, Trade

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def make_service(positions=None, trades=None):
    async def accounts(): return ['DU1']
    async def qualify(_): return Contract(conId=123, symbol='ABC', secType='STK', currency='USD')
    async def get_positions(): return positions or []
    async def get_trades(): return trades or []
    async def empty(): return []
    async def observed_summary(*, account): return [], datetime.now(UTC)
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(managed_accounts=accounts, qualify_contract=qualify,
        positions=get_positions, risk_open_trades=get_trades, account_summary=empty,
        observe_account_summary=observed_summary, portfolio=empty,
        is_connected=lambda: True, _session_generation=1, ib=object())
    return service


def position(con_id=123, account='DU1', quantity=3):
    return SimpleNamespace(account=account, contract=Contract(conId=con_id, symbol='ABC', currency='USD'),
                           position=quantity, avgCost=10)


def trade(con_id=123, account='DU1', action='BUY', total=5, remaining=2):
    return Trade(contract=Contract(conId=con_id, symbol='ABC', currency='USD'),
        order=Order(account=account, action=action, totalQuantity=total),
        orderStatus=OrderStatus(status='Submitted', remaining=remaining))


async def exposure(service):
    return await service.get_symbol_exposure(symbol='ABC', exchange='SMART', currency='USD', primary_exchange=None)


async def test_exact_contract_account_and_remaining_quantity():
    svc = make_service([position(), position(999, quantity=200), position(account='DU2', quantity=300)],
                       [trade(), trade(999, remaining=4), trade(account='DU2', remaining=4)])
    result = await exposure(svc)
    assert result.con_id == 123 and result.current_position == 3
    assert result.open_buy_quantity == 2 and result.open_order_count == 1
    assert 'completeness and freshness are not established' in result.notice


async def test_offsetting_orders_remain_visible():
    result = await exposure(make_service(trades=[trade(action='BUY'), trade(action='SELL')]))
    assert result.net_open_order_quantity == 0 and result.open_order_count == 2 and result.has_open_orders


@pytest.mark.parametrize('con_id', [123, 999])
async def test_any_accountless_position_is_rejected(con_id):
    with pytest.raises(TradingValidationError, match='position has no account'):
        await exposure(make_service(positions=[position(con_id=con_id, account='')]))


async def test_accountless_order_and_multi_account_are_rejected():
    with pytest.raises(TradingValidationError, match='order has no account'):
        await exposure(make_service(trades=[trade(con_id=999, account='')]))
    svc = make_service()
    async def accounts(): return ['DU1', 'DU2']
    svc._client.managed_accounts = accounts
    with pytest.raises(TradingValidationError, match='exactly one'):
        await exposure(svc)


@pytest.mark.parametrize('remaining, expected', [(0, 5), (None, 5), (2, 2)])
async def test_unacknowledged_remaining_is_conservatively_counted(remaining, expected):
    assert (await exposure(make_service(trades=[trade(remaining=remaining)]))).open_buy_quantity == expected


@pytest.mark.parametrize('remaining', [-1, 6])
async def test_invalid_remaining_is_rejected(remaining):
    with pytest.raises(TradingValidationError, match='remaining order quantity'):
        await exposure(make_service(trades=[trade(remaining=remaining)]))


async def test_reconnect_during_observation_is_rejected():
    svc = make_service()
    async def changed():
        svc._client._session_generation += 1
        return []
    svc._client.risk_open_trades = changed
    with pytest.raises(TradingValidationError, match='session changed'):
        await exposure(svc)


@pytest.mark.parametrize('con_id', [123, 999])
async def test_existing_fx_position_is_unmodeled(con_id):
    fx = position(con_id=con_id, quantity=-2)
    fx.contract.secType = 'CASH'
    fx.contract.multiplier = '1'
    assert (await exposure(make_service(positions=[fx]))).unmodeled_position_count == 1


async def test_invalid_quantity_on_other_position_is_rejected():
    with pytest.raises(TradingValidationError, match='position quantity is invalid'):
        await exposure(make_service(positions=[position(con_id=999, quantity=float('nan'))]))


@pytest.mark.parametrize('con_id', [123, 999])
@pytest.mark.parametrize('quantities', [(3, 3), (3, -3)])
async def test_duplicate_nonzero_contract_positions_are_rejected(con_id, quantities):
    rows = [position(con_id=con_id, quantity=quantity) for quantity in quantities]
    with pytest.raises(TradingValidationError, match='duplicate position contract IDs'):
        await exposure(make_service(positions=rows))


async def test_zero_and_other_account_rows_do_not_create_false_duplicates():
    result = await exposure(make_service(positions=[position(quantity=3), position(quantity=0),
                                                     position(account='DU2', quantity=-3)]))
    assert result.current_position == 3
    assert result.average_cost is None


async def test_boolean_average_cost_is_not_coerced_to_one():
    row = position()
    row.avgCost = True
    result = await exposure(make_service(positions=[row]))
    assert result.current_position == 3 and result.average_cost is None
