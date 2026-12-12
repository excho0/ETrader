from types import SimpleNamespace

import pytest
from ib_async import Contract, ContractDetails

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import ComboHistoryRequest
from app.services.ib_client import IBGatewayClient
from app.services.products.capabilities import contract_capabilities
from app.services.trading import TradingService


def request():
    return ComboHistoryRequest(symbol='CL', currency='usd', exchange='smart', max_bars=2,
        timeframe='1 hour', duration='2 D', what_to_show='trades', use_rth=False, legs=[
            {'con_id': 101, 'ratio': 1, 'action': 'BUY', 'exchange': 'nymex'},
            {'con_id': 102, 'ratio': 1, 'action': 'SELL', 'exchange': 'nymex'}])


@pytest.mark.asyncio
async def test_combo_history_preserves_legs_and_returns_latest_bars():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    calls = []
    async def history(contract, **kwargs):
        calls.append((contract, kwargs))
        return [SimpleNamespace(date=f'2027120{i}', open=-2, high=0, low=-3, close=-1, volume=10)
                for i in range(1, 4)]
    client.request_historical_bars = history
    service = TradingService(Settings(env='test'))
    service._client = client
    result = await service.get_combo_history(request())
    contract, args = calls[0]
    assert contract.secType == 'BAG' and contract.symbol == 'CL' and contract.exchange == 'SMART'
    assert [(leg.conId, leg.action, leg.exchange) for leg in contract.comboLegs] == [
        (101, 'BUY', 'NYMEX'), (102, 'SELL', 'NYMEX')]
    assert args['what_to_show'] == 'TRADES' and not args['use_rth']
    assert result.total_bars == 3 and result.truncated and result.data_mode == 'unknown'
    assert [bar.time for bar in result.bars] == ['20271202', '20271203']
    assert result.bars[0].close == -1 and 'derived from leg data' in result.notice
    assert result.representation == 'broker_combo' and result.leg_history is None
    assert [leg.con_id for leg in result.legs] == [101, 102]


@pytest.mark.asyncio
async def test_combo_history_falls_back_to_independent_legs_when_bag_history_unavailable():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    async def discover(query):
        contract = Contract(conId=query.con_id, secType='FUT', symbol=f'CL{query.con_id}',
                            currency='USD', exchange='NYMEX')
        return [ContractDetails(contract=contract)]
    client.discover_contracts = discover
    calls = []
    async def history(contract, **kwargs):
        calls.append(contract.secType)
        if contract.secType == 'BAG':
            raise ValueError('Unable to load historical bars: IBKR historical request failed (code 200)')
        if contract.conId == 102:
            raise ValueError('Unable to load historical bars: IBKR historical request failed (code 200)')
        return [SimpleNamespace(date='20271201', open=2, high=3, low=1, close=2.5, volume=10)]
    client.request_historical_bars = history
    service = TradingService(Settings(env='test'))
    service._client = client
    result = await service.get_combo_history(request())

    assert result.representation == 'independent_leg_histories'
    assert result.bars == [] and result.total_bars == 0 and not result.truncated
    assert result.broker_combo_error_codes == [200]
    assert result.leg_history is not None and not result.leg_history.complete
    assert result.leg_history.legs[0].bars[0].close == 2.5
    assert result.leg_history.legs[1].broker_error_codes == [200]
    assert calls == ['BAG', 'FUT', 'FUT']
    assert 'not synchronized, combined' in result.notice


def test_capabilities_distinguish_explicit_legs_from_shared_combo_id():
    bag = next(item for item in contract_capabilities().products if item.sec_type == 'BAG')
    assert bag.generic_quote == bag.generic_history == 'unsupported'
    assert bag.explicit_combo_quote == bag.explicit_combo_history == 'conditional'
    assert bag.guarded_paper_execution == 'unsupported'


@pytest.mark.asyncio
async def test_combo_history_rejects_reconnect():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    async def history(contract, **kwargs):
        client._session_generation += 1
        return []
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.request_historical_bars = history
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.combo_contract_history(request())


async def test_combo_history_rejects_replaced_broker_object():
    from ib_async import IB
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    async def history(contract, **kwargs):
        client._ib = IB()
        return []
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.request_historical_bars = history
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.combo_contract_history(request())


async def test_combo_history_redacts_unexpected_value_error():
    service = TradingService(Settings(env='test'))
    async def history(_query): raise ValueError('PRIVATE_BROKER_CANARY')
    service._client.combo_contract_history = history
    from app.models.trading import ComboLegHistoryResponse
    async def empty_legs(query):
        return ComboLegHistoryResponse(symbol=query.symbol, currency=query.currency, exchange=query.exchange,
            timeframe=query.timeframe, duration=query.duration, what_to_show=query.what_to_show,
            use_rth=query.use_rth, complete=False, session_consistent=True, legs=[])
    service.get_combo_leg_history = empty_legs
    result = await service.get_combo_history(request())
    assert result.representation == 'independent_leg_histories'
    assert result.broker_combo_error_codes == []
    assert 'PRIVATE_BROKER_CANARY' not in result.model_dump_json()


def test_combo_history_http_requires_read_scope():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings
    from app.models.trading import ComboHistoryResponse
    settings = Settings(env='test', auth_enabled=True, auth_agent_token='read-token', auth_execute_token='execute-token')
    class Service:
        historical_request_timeout_seconds = 30
        def historical_total_timeout_seconds(self, requests): return requests * 30 + 3

        async def get_combo_history(self, query):
            return ComboHistoryResponse(symbol=query.symbol, currency=query.currency, exchange=query.exchange,
                legs=query.legs, timeframe=query.timeframe, duration=query.duration, what_to_show=query.what_to_show,
                use_rth=query.use_rth, total_bars=0, truncated=False, bars=[])
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_trading_service] = lambda: Service()
    with TestClient(app) as http:
        payload = request().model_dump(mode='json')
        url = '/trading/contracts/combo-history'
        assert http.post(url, json=payload).status_code == 401
        response = http.post(url, json=payload, headers={'Authorization': 'Bearer read-token'})
        assert response.status_code == 200 and response.json()['data_mode'] == 'unknown'
        assert 'response limits do not cap upstream' in response.json()['notice']
