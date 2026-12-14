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
async def test_open_orders_reject_invalid_quantity():
    with pytest.raises(TradingValidationError, match='invalid quantity'):
        await make_service([trade(quantity=float('nan'))]).get_generic_open_orders()


@pytest.mark.asyncio
async def test_open_orders_reject_reconnect():
    service = make_service([])
    async def changed():
        service._client._session_generation += 1
        return []
    service._client.open_trades = changed
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_generic_open_orders()


async def test_orders_are_filtered_by_managed_account_without_guessing():
    service = make_service([trade('DU1'), trade('DU2')])
    async def accounts(): return ['DU1', 'DU2']
    service._client.managed_accounts = accounts
    with pytest.raises(TradingValidationError, match='Select an account'):
        await service.get_generic_open_orders()
    result = await service.get_generic_open_orders('DU2')
    assert result.account == 'DU2' and len(result.orders) == 1
    assert result.orders[0].account == 'DU2'
    with pytest.raises(TradingValidationError, match='not available'):
        await service.get_generic_open_orders('DU3')


async def test_unattributed_orders_remain_visible_without_account_assignment():
    unassigned = trade(' ')
    unassigned.order.orderId = 5
    result = await make_service([trade('DU1'), unassigned]).get_generic_open_orders('DU1')

    assert [order.order_id for order in result.orders] == [4, 5]
    assert [order.account for order in result.orders] == ['DU1', None]
    assert any('no broker-reported account' in warning for warning in result.warnings)


async def test_combo_legs_are_preserved_with_reconciliation_warning():
    from ib_async import ComboLeg
    item = trade()
    item.contract.secType = 'BAG'
    item.contract.conId = 0
    item.contract.comboLegs = [ComboLeg(conId=123, ratio=1, action='BUY', exchange='SMART'),
                               ComboLeg(conId=456, ratio=2, action='SELL', exchange='SMART')]
    result = await make_service([item]).get_generic_open_orders()
    assert [leg.con_id for leg in result.orders[0].combo_legs] == [123, 456]
    assert result.orders[0].combo_legs[1].ratio == 2
    assert any('reconcilable' in warning for warning in result.warnings)


def test_generic_open_order_api_requires_read_access():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: make_service([trade()])
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, env='test', auth_enabled=True,
                                                               auth_agent_token='read-only-test-token')
    with TestClient(app) as http:
        assert http.get('/trading/contracts/open-orders').status_code == 401
        response = http.get('/trading/contracts/open-orders', headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200 and response.json()['orders'][0]['sec_type'] == 'FUT'
