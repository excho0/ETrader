import pytest
from ib_async import Contract, ContractDetails, OptionChain

from app.core.config import Settings
from app.models.trading import OptionChainRequest
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


@pytest.mark.asyncio
async def test_option_chain_preserves_classes_and_reports_truncation():
    service = TradingService(Settings(env="test"))
    underlying = Contract(secType="STK", conId=100, symbol="SPY")
    chain = OptionChain(exchange="SMART", underlyingConId="100", tradingClass="SPY", multiplier="100",
                        expirations=["20281215", "20271217"], strikes=[110, 90, 100])
    async def get_chains(query): return underlying, [chain]
    service._client.option_chains = get_chains
    result = await service.get_option_chains(OptionChainRequest(underlying_con_id=100,
        underlying_exchange="SMART", max_expirations=1, max_strikes=2))
    assert result.truncated and result.chains[0].truncated
    assert result.chains[0].expirations == ["20271217"]
    assert result.chains[0].strikes == [90, 100]
    assert result.chains[0].total_strikes == 3
    assert "not a guarantee" in result.notice


@pytest.mark.asyncio
async def test_futures_option_chain_requires_explicit_exchange():
    client = IBGatewayClient(Settings(env="test"))
    async def connected(): pass
    client.ensure_connected = connected
    client._session_generation = 1
    client.is_connected = lambda: True
    contract = Contract(secType="FUT", conId=123, symbol="ES")
    async def discover(query): return [ContractDetails(contract=contract)]
    client.discover_contracts = discover
    from app.core.errors import TradingValidationError
    with pytest.raises(TradingValidationError, match="futures_options_exchange"):
        await client.option_chains(OptionChainRequest(underlying_con_id=123, underlying_exchange="CME"))

    calls = []
    client._ib.client.getReqId = lambda: 1
    def request(req_id, *args):
        calls.append(args)
        client._ib.wrapper.securityDefinitionOptionParameterEnd(req_id)
    client._ib.client.reqSecDefOptParams = request
    await client.option_chains(OptionChainRequest(underlying_con_id=123,
        underlying_exchange="CME", futures_options_exchange="cme"))
    assert calls == [("ES", "CME", "FUT", 123)]


@pytest.mark.asyncio
async def test_option_chains_reject_reconnect():
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env="test"))
    async def connected(): pass
    async def discover(query):
        client._session_generation += 1
        return [ContractDetails(contract=Contract(secType="STK", conId=123, symbol="SPY"))]
    client.ensure_connected = connected
    client._session_generation = 1
    client.is_connected = lambda: True
    client.discover_contracts = discover
    with pytest.raises(TradingValidationError, match="session changed"):
        await client.option_chains(OptionChainRequest(underlying_con_id=123, underlying_exchange="SMART"))


@pytest.mark.asyncio
@pytest.mark.parametrize('chain_id', ['101', 'not-an-id', True])
async def test_option_chain_rejects_invalid_or_different_underlying(chain_id):
    from app.core.errors import TradingValidationError
    service = TradingService(Settings(env='test'))
    underlying = Contract(secType='STK', conId=100, symbol='SPY')
    chain = OptionChain(exchange='SMART', underlyingConId=chain_id, tradingClass='SPY',
                        multiplier='100', expirations=[], strikes=[])
    async def get_chains(query): return underlying, [chain]
    service._client.option_chains = get_chains
    with pytest.raises(TradingValidationError, match='underlying'):
        await service.get_option_chains(OptionChainRequest(underlying_con_id=100, underlying_exchange='SMART'))


async def test_broker_value_error_does_not_leak():
    from app.core.errors import TradingValidationError
    service = TradingService(Settings(env='test'))
    async def fail(_query):
        raise ValueError('PRIVATE_BROKER_CANARY')
    service._client.option_chains = fail
    with pytest.raises(TradingValidationError) as captured:
        await service.get_option_chains(OptionChainRequest(underlying_con_id=123, underlying_exchange='SMART'))
    assert 'PRIVATE_BROKER_CANARY' not in str(captured.value)
    assert captured.value.__context__ is None


def test_option_chain_http_route_requires_read_scope_and_rejects_boolean_id():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings
    from app.models.trading import OptionChainsResponse

    settings = Settings(env='test', auth_enabled=True, auth_agent_token='read-token', auth_execute_token='execute-token')
    class Service:
        async def get_option_chains(self, query):
            return OptionChainsResponse(underlying_con_id=query.underlying_con_id, underlying_symbol='ABC',
                                        underlying_sec_type='STK', chains=[], total_chains=0, truncated=False)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_trading_service] = lambda: Service()
    with TestClient(app) as http:
        url = '/trading/contracts/option-chains'
        body = {'underlying_con_id': 123, 'underlying_exchange': 'SMART'}
        assert http.post(url, json=body).status_code == 401
        headers = {'Authorization': 'Bearer read-token'}
        assert http.post(url, json=body, headers=headers).status_code == 200
        assert http.post(url, json={**body, 'underlying_con_id': True}, headers=headers).status_code == 422


@pytest.mark.parametrize('scenario', ['replacement', 'multiple', 'mismatch'])
async def test_underlying_resolution_rejects_replacement_or_ambiguity(scenario):
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env='test'))
    client._session_generation = 1
    client.is_connected = lambda: True
    async def connected(): pass
    async def discover(_query):
        contract = Contract(secType='STK', conId=124 if scenario == 'mismatch' else 123, symbol='ABC')
        if scenario == 'replacement':
            from ib_async import IB
            client._ib = IB()
        row = ContractDetails(contract=contract)
        return [row, row] if scenario == 'multiple' else [row]
    client.ensure_connected = connected
    client.discover_contracts = discover
    with pytest.raises(TradingValidationError):
        await client.option_chains(OptionChainRequest(underlying_con_id=123, underlying_exchange='SMART'))
    assert client._option_chain_observer is None
