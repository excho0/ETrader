from types import SimpleNamespace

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
    client.is_connected = lambda: True
    contract = Contract(secType="FUT", conId=123, symbol="ES")
    async def discover(query): return [ContractDetails(contract=contract)]
    client.discover_contracts = discover
    with pytest.raises(ValueError, match="futures_options_exchange"):
        await client.option_chains(OptionChainRequest(underlying_con_id=123, underlying_exchange="CME"))

    calls = []
    async def request(*args):
        calls.append(args)
        return []
    client._ib = SimpleNamespace(reqSecDefOptParamsAsync=request)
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
