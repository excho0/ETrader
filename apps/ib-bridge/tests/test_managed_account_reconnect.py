import asyncio
from types import SimpleNamespace

import pytest
from ib_async import Contract, ContractDetails

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import (BrokerMarginPreviewRequest, CancelPnLSubscriptionRequest, CashSizingRequest,
                                GenericContractPnLRequest, InstrumentContractSpec)
from app.services.trading import TradingService


@pytest.mark.asyncio
@pytest.mark.parametrize(('method', 'reconnect_on'), [
    ('account_pnl', 2), ('symbol_pnl', 2), ('symbol_pnl', 3), ('cancel_pnl', 2),
    ('account_risk', 2), ('portfolio_risk', 2), ('sizing', 2),
    ('generic_portfolio', 2), ('generic_orders', 2),
    ('generic_pnl', 2), ('generic_pnl', 3), ('margin', 1), ('margin', 2),
])
async def test_reconnect_during_account_lookup_is_never_accepted(method, reconnect_on):
    service = TradingService(Settings(env='test'))
    state = SimpleNamespace(_session_generation=1, connected=True, calls=0, margin_requests=0, pnl_requests=0)
    async def accounts():
        state.calls += 1
        await asyncio.sleep(0)
        if state.calls == reconnect_on:
            state._session_generation += 1
        return ['DU123']  # The same account name must not hide the reconnect.
    async def connected(): pass
    async def summary():
        return [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='USD', value='1000')]
    async def empty(): return []
    async def qualify(spec): return Contract(conId=123, secType='OPT', symbol='ABC', currency='USD')
    async def discover(query): return [ContractDetails(contract=await qualify(None))]
    async def pnl(**kwargs):
        state.pnl_requests += 1
        return None, None
    async def cancel(**kwargs): return False
    async def margin(query):
        state.margin_requests += 1
        return Contract(conId=123), object()
    state.managed_accounts, state.ensure_connected = accounts, connected
    state.is_connected = lambda: state.connected
    state.account_summary, state.positions, state.portfolio = summary, empty, empty
    state.broker_portfolio, state.open_trades = empty, empty
    state.qualify_contract, state.discover_contracts = qualify, discover
    state.account_pnl = state.symbol_pnl_single = pnl
    state.cancel_pnl_subscription, state.broker_margin_preview = cancel, margin
    state.connected_mode = 'paper'
    service._client = state
    spec = InstrumentContractSpec(symbol='ABC')
    actions = {
        'account_pnl': lambda: service.get_account_pnl(),
        'symbol_pnl': lambda: service.get_symbol_pnl(spec),
        'cancel_pnl': lambda: service.cancel_pnl_subscription(CancelPnLSubscriptionRequest(account='DU123')),
        'account_risk': lambda: service.get_account_risk_snapshot(),
        'portfolio_risk': lambda: service.get_portfolio_risk_snapshot(),
        'sizing': lambda: service.get_cash_sizing(CashSizingRequest(symbol='ABC', reference_price=10,
            budget_type='net_liquidation_percent', budget_value=10)),
        'generic_portfolio': lambda: service.get_generic_portfolio(),
        'generic_orders': lambda: service.get_generic_open_orders(),
        'generic_pnl': lambda: service.get_generic_contract_pnl(GenericContractPnLRequest(con_id=123, exchange='SMART')),
        'margin': lambda: service.broker_margin_preview(BrokerMarginPreviewRequest(con_id=123, exchange='SMART',
            account='DU123', action='BUY', quantity=1, limit_price=10)),
    }
    with pytest.raises(TradingValidationError, match='session'):
        await actions[method]()
    if method == 'margin' and reconnect_on == 1:
        assert state.margin_requests == 0
    if method in {'symbol_pnl', 'generic_pnl'} and reconnect_on == 2:
        assert state.pnl_requests == 0
