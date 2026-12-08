import pytest
from ib_async import Contract, ContractDetails, OptionComputation, Ticker

from app.core.config import Settings
from app.models.trading import GenericContractQuoteRequest
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


pytestmark = pytest.mark.usefixtures('mock_contract_session')


@pytest.mark.asyncio
async def test_generic_quote_falls_back_to_delayed_and_preserves_product():
    client = IBGatewayClient(Settings(env="test"))
    contract = Contract(secType="OPT", conId=123, symbol="SPY", currency="USD", exchange="SMART")
    requested = []
    async def discover(query): return [ContractDetails(contract=contract)]
    async def data(contract, *, market_data_type, signed_quotes):
        assert signed_quotes
        requested.append(market_data_type)
        ticker = Ticker()
        ticker.marketDataType = market_data_type
        if market_data_type == 3:
            ticker.bid, ticker.ask, ticker.last = 4.5, 4.7, 4.6
            ticker.modelGreeks = OptionComputation(tickAttrib=0, impliedVol=0.25, delta=0.4, vega=-2)
        return ticker
    client.discover_contracts = discover
    client.request_market_data = data
    service = TradingService(Settings(env="test"))
    service._client = client
    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange="SMART"))
    assert requested == [1, 3]
    assert result.sec_type == "OPT" and result.data_mode == "delayed"
    assert result.bid == 4.5 and result.ask == 4.7
    assert result.model_greeks.delta == 0.4 and result.model_greeks.implied_volatility == 0.25
    assert result.model_greeks.vega is None


@pytest.mark.asyncio
async def test_generic_quote_rejects_ambiguous_and_combo_contracts():
    client = IBGatewayClient(Settings(env="test"))
    async def ambiguous(query): return [ContractDetails(contract=Contract(secType="STK", conId=123))] * 2
    client.discover_contracts = ambiguous
    with pytest.raises(ValueError, match="exactly one"):
        await client.generic_contract_quote(con_id=123, exchange="SMART")
    async def combo(query): return [ContractDetails(contract=Contract(secType="BAG", conId=123))]
    client.discover_contracts = combo
    with pytest.raises(ValueError, match="BAG"):
        await client.generic_contract_quote(con_id=123, exchange="SMART")


@pytest.mark.asyncio
async def test_generic_quote_reports_broker_entitlement_error():
    client = IBGatewayClient(Settings(env="test"))
    contract = Contract(secType="STK", conId=123, symbol="INTC", exchange="SMART", currency="USD")
    async def discover(query): return [ContractDetails(contract=contract)]
    async def data(contract, *, market_data_type, signed_quotes):
        assert signed_quotes
        ticker = Ticker()
        ticker._etrader_market_data_errors = [(10089, "Market data subscription required")]
        return ticker
    client.discover_contracts = discover
    client.request_market_data = data
    service = TradingService(Settings(env="test"))
    service._client = client
    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange="SMART"))
    assert not result.quote_available and result.data_mode == "unavailable"
    assert "10089" in result.availability_note and "subscription" in result.availability_note


@pytest.mark.asyncio
async def test_signed_and_zero_quotes_require_size_and_survive_response():
    client = IBGatewayClient(Settings(env='test'))
    contract = Contract(secType='FUT', conId=123, symbol='CL', exchange='NYMEX', currency='USD')
    async def discover(_): return [ContractDetails(contract=contract)]
    calls = []
    async def data(_, *, market_data_type, signed_quotes):
        calls.append((market_data_type, signed_quotes))
        ticker = Ticker(marketDataType=market_data_type)
        ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = -1, 3, 0, 2
        ticker.last, ticker.lastSize, ticker.close = -2, 0, -1
        return ticker
    client.discover_contracts = discover
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange='NYMEX'))
    assert calls == [(1, True)] and result.quote_available
    assert (result.bid, result.bid_size, result.ask, result.ask_size) == (-1, 3, 0, 2)
    assert result.last is None and result.last_size is None and result.close is None


@pytest.mark.asyncio
async def test_ambiguous_nonpositive_values_do_not_suppress_delayed_fallback():
    client = IBGatewayClient(Settings(env='test'))
    contract = Contract(secType='FUT', conId=123, symbol='CL', exchange='NYMEX', currency='USD')
    async def discover(_): return [ContractDetails(contract=contract)]
    calls = []
    async def data(_, *, market_data_type, signed_quotes):
        calls.append(market_data_type)
        ticker = Ticker(marketDataType=market_data_type)
        if market_data_type == 1:
            ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize, ticker.close = -1, 0, 0, 0, -1
        else:
            ticker.bid, ticker.bidSize = -5, 4
        return ticker
    client.discover_contracts = discover
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange='NYMEX'))
    assert calls == [1, 3] and result.data_mode == 'delayed'
    assert result.bid == -5 and result.bid_size == 4 and result.ask is None


def test_generic_quote_values_reject_nonfinite_and_ambiguous_values():
    from app.services.products.quote_values import generic_quote_values
    from types import SimpleNamespace
    values = generic_quote_values(SimpleNamespace(bid=float('nan'), bidSize=10, ask=-1, askSize=0,
                                                   last=0, lastSize=float('inf'), close=0))
    assert all(value is None for value in values.values())


@pytest.mark.parametrize(('sec_type', 'multiplier', 'delta', 'mode', 'expected'), [
    ('OPT', '100', 0.4, 'live', 40),
    ('OPT', '100', -0.6, 'delayed', -60),
    ('FOP', '2.5', 0, 'live', 0),
    ('OPT', '', 0.4, 'live', None),
    ('OPT', '0', 0.4, 'live', None),
    ('OPT', 'nan', 0.4, 'live', None),
    ('OPT', '1e308', 0.4, 'live', None),
    ('OPT', '100', -2, 'live', None),
    ('OPT', '100', 1.1, 'live', None),
    ('OPT', '100', float('nan'), 'live', None),
    ('OPT', '100', 0.4, 'unavailable', None),
    ('STK', '100', 0.4, 'live', None),
])
async def test_option_model_sensitivity_uses_broker_multiplier_and_valid_delta(sec_type, multiplier, delta, mode, expected, connected_contract_stub):
    contract = Contract(secType=sec_type, conId=123, symbol='XYZ', currency='USD', exchange='SMART', multiplier=multiplier)
    ticker = Ticker(bid=1, ask=2, modelGreeks=OptionComputation(tickAttrib=0, delta=delta))
    async def quote(**kwargs): return contract, ticker, mode, None
    service = TradingService(Settings(env='test'))
    service._client = connected_contract_stub(generic_contract_quote=quote)
    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange='SMART'))
    if expected is None:
        assert result.model_sensitivity is None
    else:
        value = result.model_sensitivity
        assert value.premium_change_per_underlying_unit_for_one_long_contract == pytest.approx(expected)
        assert value.quote_currency == 'USD' and value.model_delta == delta
        assert 'Not maximum loss' in value.notice and 'freshness' in value.notice


async def test_option_model_sensitivity_requires_currency_and_model_greeks(connected_contract_stub):
    contract = Contract(secType='OPT', conId=123, multiplier='100', currency='')
    async def quote(**kwargs): return contract, Ticker(), 'live', None
    service = TradingService(Settings(env='test'))
    service._client = connected_contract_stub(generic_contract_quote=quote)
    assert (await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange='SMART'))).model_sensitivity is None
