import asyncio
from types import SimpleNamespace

import pytest
from ib_async import Contract, Order, OrderStatus, Position, Trade

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def broker():
    state = SimpleNamespace(_session_generation=1, connected=True, calls=0, change=False)
    contract = Contract(conId=1, secType='STK', symbol='ABC', currency='USD', exchange='SMART')
    async def ensure(): pass
    async def observe(kind):
        state.calls += 1
        await asyncio.sleep(0)
        if state.change:
            state._session_generation += 1
        if kind == 'summary':
            return [SimpleNamespace(account='DU123', tag='Test', currency='USD', value=str(state._session_generation))]
        if kind == 'positions':
            return [Position(account='DU123', contract=contract, position=state._session_generation, avgCost=10)]
        return [Trade(contract=contract, order=Order(orderId=state._session_generation, action='BUY',
                      orderType='LMT', totalQuantity=1), orderStatus=OrderStatus(status='Submitted'))]
    async def summary(): return await observe('summary')
    async def positions(): return await observe('positions')
    async def trades(): return await observe('trades')
    state.ensure_connected = ensure
    state.is_connected = lambda: state.connected
    state.account_summary, state.positions, state.open_trades = summary, positions, trades
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['get_account_summary', 'get_positions', 'get_open_orders'])
async def test_account_cache_is_bound_to_connection_and_rejects_midflight_changes(method):
    service = TradingService(Settings(env='test'))
    service._client = client = broker()
    recorded = []
    service._record_position_snapshot = lambda *args, **kwargs: recorded.append(True)
    observe = getattr(service, method)
    first, simultaneous = await asyncio.gather(observe(), observe())
    assert first == simultaneous and client.calls == 1
    client._session_generation = 2
    assert await observe() != first and client.calls == 2
    saved = len(recorded)
    client._session_generation = 3
    client.change = True
    with pytest.raises(TradingValidationError, match='session changed'):
        await observe()
    assert len(recorded) == saved
    client.connected = False
    with pytest.raises(TradingValidationError, match='session unavailable'):
        await observe()
