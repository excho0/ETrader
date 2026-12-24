from types import SimpleNamespace

import pytest
from ib_async import Contract, ContractDetails

from app.core.config import Settings
from app.models.trading import ContractDiscoveryRequest, GenericHistoryRequest
from app.services.ib_client import IBGatewayClient
from app.services.products.capabilities import contract_capabilities
from app.services.trading import TradingService

GENERIC_HISTORY_SEC_TYPES = tuple(
    capability.sec_type for capability in contract_capabilities().products
    if capability.generic_history != "unsupported"
)


@pytest.mark.asyncio
async def test_history_preserves_product_and_returns_latest_bars():
    service = TradingService(Settings(env="test"))
    contract = Contract(secType="FUT", conId=100, symbol="ES", exchange="CME", currency="USD")
    bars = [SimpleNamespace(date=f"2027120{i}", open=1, high=2, low=0.5, close=1.5, volume=10)
            for i in range(1, 4)]
    async def history(query): return contract, bars
    service._client.generic_contract_history = history
    result = await service.get_generic_history(GenericHistoryRequest(
        contract=ContractDiscoveryRequest(con_id=100, exchange="CME"), max_bars=2))
    assert result.sec_type == "FUT" and result.total_bars == 3 and result.truncated
    assert [bar.time for bar in result.bars] == ["20271202", "20271203"]
    assert result.data_mode == "unknown"


@pytest.mark.asyncio
async def test_history_rejects_ambiguous_and_combo_results():
    client = IBGatewayClient(Settings(env="test"))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    async def ambiguous(query): return [ContractDetails(contract=Contract(conId=1))] * 2
    client.discover_contracts = ambiguous
    query = GenericHistoryRequest(contract=ContractDiscoveryRequest(con_id=1))
    with pytest.raises(ValueError, match="exactly one"):
        await client.generic_contract_history(query)
    async def combo(query): return [ContractDetails(contract=Contract(secType="BAG", conId=1))]
    client.discover_contracts = combo
    with pytest.raises(ValueError, match="combination"):
        await client.generic_contract_history(query)


@pytest.mark.asyncio
async def test_fop_history_accepts_only_exact_cme_event_contract_returned_as_ec():
    from app.core.errors import TradingValidationError

    client = IBGatewayClient(Settings(env="test"))
    client._session_generation = 1

    async def connected():
        return None

    client.ensure_connected = connected
    client.is_connected = lambda: True
    contract = Contract(secType="EC", conId=123, symbol="NQ", currency="USD", exchange="CME",
                        tradingClass="ECNQ", lastTradeDateOrContractMonth="202701", strike=20000,
                        right="C", multiplier="100")
    requested = []

    async def history(resolved, **kwargs):
        requested.append(resolved.conId)
        return []

    async def discover(_query):
        return [ContractDetails(contract=contract, eventContract1="event metadata")]

    client.request_historical_bars = history
    client.discover_contracts = discover
    query = GenericHistoryRequest(contract=ContractDiscoveryRequest(
        sec_type="FOP", con_id=123, symbol="NQ", exchange="CME", currency="USD",
        trading_class="ECNQ", expiry="202701", strike=20000, right="C", multiplier="100"))
    resolved, _ = await client.generic_contract_history(query)
    assert resolved.secType == "EC" and requested == [123]

    contract.tradingClass = "NQ"
    with pytest.raises(TradingValidationError, match="identity"):
        await client.generic_contract_history(query)
    assert requested == [123]


@pytest.mark.parametrize('sec_type', ['NEWS', 'FUT+CONTFUT'])
async def test_generic_history_rejects_discovery_only_selectors(sec_type):
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    async def discover(query):
        return [ContractDetails(contract=Contract(secType=sec_type, conId=1))]
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.discover_contracts = discover
    query = GenericHistoryRequest(contract=ContractDiscoveryRequest(con_id=1, sec_type=sec_type))
    with pytest.raises(ValueError, match='Discovery-only selectors'):
        await client.generic_contract_history(query)


@pytest.mark.parametrize("sec_type", GENERIC_HISTORY_SEC_TYPES)
async def test_generic_history_routes_each_advertised_security_type(sec_type):
    client = IBGatewayClient(Settings(env="test"))
    client._session_generation = 1
    is_returned_event_type = sec_type == "EC"
    request_sec_type = "FOP" if is_returned_event_type else sec_type
    exchange = "CME" if is_returned_event_type else "SMART"
    trading_class = "ECNQ" if is_returned_event_type else "XYZ"
    contract = Contract(secType=sec_type, conId=123, symbol="XYZ", currency="USD", exchange=exchange,
                        tradingClass=trading_class)
    requested = []

    async def connected():
        return None

    async def discover(query):
        return [ContractDetails(contract=contract, eventContract1="event metadata" if is_returned_event_type else "")]

    async def history(requested_contract, **kwargs):
        requested.append(requested_contract.secType)
        return []

    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.discover_contracts = discover
    client.request_historical_bars = history
    query = GenericHistoryRequest(contract=ContractDiscoveryRequest(
        con_id=123, sec_type=request_sec_type, exchange=exchange,
        trading_class=trading_class if is_returned_event_type else ""))
    resolved, bars = await client.generic_contract_history(query)

    assert resolved.secType == sec_type
    assert bars == []
    assert requested == [sec_type]


@pytest.mark.asyncio
async def test_history_rejects_session_change_before_requesting_bars():
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env="test"))
    async def connected(): pass
    async def discover(query):
        client._session_generation += 1
        return [ContractDetails(contract=Contract(secType="STK", conId=1))]
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.discover_contracts = discover
    with pytest.raises(TradingValidationError, match="session changed"):
        await client.generic_contract_history(GenericHistoryRequest(contract=ContractDiscoveryRequest(con_id=1)))


@pytest.mark.parametrize('timeout', [0, -1, float('inf'), 301])
async def test_history_rejects_unbounded_timeout_before_connect(timeout):
    from unittest.mock import AsyncMock
    from app.core.errors import TradingValidationError

    client = IBGatewayClient(Settings(env='test').model_copy(update={'ib_request_timeout_seconds': timeout}))
    client.ensure_connected = AsyncMock()
    with pytest.raises(TradingValidationError, match='finite timeout'):
        await client.request_historical_bars(Contract(conId=1), symbol='ABC', timeframe='1 day', duration='1 D',
                                             what_to_show='TRADES', use_rth=True)
    client.ensure_connected.assert_not_awaited()


def test_history_api_requires_read_access():
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings

    contract = Contract(secType='STK', conId=123, symbol='XYZ', currency='USD', exchange='SMART')
    async def history(query):
        return contract, [SimpleNamespace(date='2026-01-02', open=1, high=3, low=1, close=2)]
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(generic_contract_history=history)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, env='test', auth_enabled=True,
                                                               auth_agent_token='read-only-test-token')
    payload = {'contract': {'con_id': 123, 'exchange': 'SMART'}}
    with TestClient(app) as http:
        assert http.post('/trading/contracts/history', json=payload).status_code == 401
        response = http.post('/trading/contracts/history', json=payload,
                             headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200
    assert response.json()['data_mode'] == 'unknown'
    assert 'does not limit the upstream' in response.json()['notice']
