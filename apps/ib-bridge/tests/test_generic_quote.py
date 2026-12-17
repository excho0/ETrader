import pytest
from ib_async import Contract, ContractDetails, OptionComputation, Ticker

from app.core.config import Settings
from app.models.trading import GenericContractQuoteRequest
from app.services.ib_client import IBGatewayClient
from app.services.products.capabilities import contract_capabilities
from app.services.trading import TradingService

GENERIC_QUOTE_SEC_TYPES = tuple(
    capability.sec_type for capability in contract_capabilities().products
    if capability.generic_quote != "unsupported"
)


@pytest.mark.asyncio
async def test_generic_quote_falls_back_to_delayed_and_preserves_product():
    client = IBGatewayClient(Settings(env="test"))
    contract = Contract(secType="OPT", conId=123, symbol="SPY", currency="USD", exchange="SMART")
    requested = []
    async def discover(query): return [ContractDetails(contract=contract)]
    async def data(contract, *, market_data_type, signed_quotes=False):
        requested.append(market_data_type)
        ticker = Ticker()
        ticker.marketDataType = market_data_type
        if market_data_type == 3:
            ticker.bid, ticker.ask, ticker.last = 4.5, 4.7, 4.6
            ticker.modelGreeks = OptionComputation(tickAttrib=0, impliedVol=0.25, delta=0.4, vega=-2)
        return ticker
    client.discover_contracts = discover
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.request_market_data = data
    service = TradingService(Settings(env="test"))
    service._client = client
    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange="SMART"))
    assert requested == [1, 3]
    assert result.sec_type == "OPT" and result.data_mode == "delayed"
    assert result.bid == 4.5 and result.ask == 4.7
    assert result.model_greeks.delta == 0.4 and result.model_greeks.implied_volatility == 0.25
    assert result.model_greeks.vega is None
    assert result.event_contract is None


@pytest.mark.parametrize(("sec_type", "exchange", "trading_class", "right", "issuer", "outcome", "payout"), [
    ("OPT", "FORECASTX", "FF", "C", "FORECASTX", "YES", 1.0),
    ("FOP", "CME", "ECNQ", "P", "CME", "NO", 100.0),
])
async def test_event_contract_quote_discloses_documented_terms_but_keeps_execution_blocked(
    sec_type, exchange, trading_class, right, issuer, outcome, payout,
):
    from types import SimpleNamespace

    contract = Contract(secType=sec_type, conId=123, symbol="FF", currency="USD",
                        exchange=exchange, tradingClass=trading_class, right=right, multiplier="1")
    details = SimpleNamespace(
        contract=contract,
        eventContract1="event metadata",
        eventContractDescription1="question details",
        eventContractDescription2="settlement details",
    )
    ticker = Ticker()
    ticker.bid, ticker.bidSize = 0.4, 1
    ticker.ask, ticker.askSize = 0.45, 1

    async def quote(**kwargs):
        return contract, details, ticker, "live"

    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(generic_contract_quote=quote)
    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange=exchange))

    context = result.event_contract
    assert context is not None
    assert (context.issuer, context.outcome) == (issuer, outcome)
    assert context.payout_at_expiry_if_in_the_money == payout
    assert context.payout_currency == "USD"
    assert context.bid_ask_semantics == (
        "highest_bid_and_buy_yes_ask" if issuer == "FORECASTX" else "cme_option_style"
    )
    assert context.order_type == "LMT"
    assert context.time_in_force == ["DAY", "GTC", "IOC"]
    assert context.short_selling_permitted is False and context.execution_enabled is False
    assert result.bid == 0.4 and result.ask == 0.45
    assert "question details" not in result.model_dump_json()


async def test_unclassified_event_metadata_has_no_payout_or_execution_support():
    from types import SimpleNamespace

    contract = Contract(secType="FOP", conId=123, symbol="XYZ", currency="USD",
                        exchange="OTHER", tradingClass="UNKNOWN", right="C")
    details = SimpleNamespace(contract=contract, eventContract1="opaque event metadata")
    ticker = Ticker()
    ticker.bid, ticker.bidSize = 1, 1
    ticker.ask, ticker.askSize = 2, 1

    async def quote(**kwargs):
        return contract, details, ticker, "live"

    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(generic_contract_quote=quote)
    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange="OTHER"))

    assert result.event_contract is not None
    assert result.event_contract.issuer == "UNKNOWN"
    assert result.event_contract.payout_at_expiry_if_in_the_money is None
    assert result.event_contract.bid_ask_semantics == "raw_broker_fields"
    assert result.event_contract.execution_enabled is False


@pytest.mark.parametrize(("sec_type", "exchange", "trading_class", "expected_issuer"), [
    ("OPT", "FORECASTX", "FF", "FORECASTX"),
    ("FOP", "CME", "ECNQ", "CME"),
    ("EC", "CME", "ECNQ", "CME"),
])
async def test_event_quote_classification_uses_tws_sec_type_and_trading_class(
    sec_type, exchange, trading_class, expected_issuer,
):
    from types import SimpleNamespace

    contract = Contract(secType=sec_type, conId=123, symbol="FF", currency="USD",
                        exchange=exchange, tradingClass=trading_class, right="C")
    details = SimpleNamespace(contract=contract)
    ticker = Ticker()
    ticker.bid, ticker.bidSize = 0.4, 1
    ticker.ask, ticker.askSize = 0.45, 1

    async def quote(**kwargs):
        return contract, details, ticker, "live"

    service = TradingService(Settings(env="test"))
    service._client = SimpleNamespace(generic_contract_quote=quote)
    result = await service.get_generic_contract_quote(
        GenericContractQuoteRequest(con_id=123, exchange=exchange),
    )

    if expected_issuer is None:
        assert result.event_contract is None
    else:
        assert result.event_contract is not None
        assert result.event_contract.issuer == expected_issuer
        assert result.event_contract.execution_enabled is False


@pytest.mark.asyncio
async def test_generic_quote_rejects_ambiguous_and_combo_contracts():
    client = IBGatewayClient(Settings(env="test"))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    async def ambiguous(query): return [ContractDetails(contract=Contract(secType="STK", conId=123))] * 2
    client.discover_contracts = ambiguous
    with pytest.raises(ValueError, match="exactly one"):
        await client.generic_contract_quote(con_id=123, exchange="SMART")
    async def combo(query): return [ContractDetails(contract=Contract(secType="BAG", conId=123))]
    client.discover_contracts = combo
    with pytest.raises(ValueError, match="BAG"):
        await client.generic_contract_quote(con_id=123, exchange="SMART")


@pytest.mark.parametrize('sec_type', ['NEWS', 'FUT+CONTFUT'])
async def test_generic_quote_rejects_discovery_only_selectors(sec_type):
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    async def discover(query):
        return [ContractDetails(contract=Contract(secType=sec_type, conId=123))]
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.discover_contracts = discover
    with pytest.raises(ValueError, match='Generic quotes do not support'):
        await client.generic_contract_quote(con_id=123, exchange='SMART')


@pytest.mark.parametrize("sec_type", GENERIC_QUOTE_SEC_TYPES)
async def test_generic_quote_routes_each_advertised_security_type(sec_type):
    client = IBGatewayClient(Settings(env="test"))
    client._session_generation = 1
    requested = []
    contract = Contract(secType=sec_type, conId=123, symbol="XYZ", currency="USD", exchange="SMART")

    async def connected():
        return None

    async def discover(query):
        return [ContractDetails(contract=contract)]

    async def market_data(requested_contract, *, market_data_type, signed_quotes=False):
        requested.append((requested_contract.secType, market_data_type))
        ticker = Ticker()
        ticker.marketDataType = market_data_type
        ticker.bid, ticker.ask, ticker.last = 10, 11, 10.5
        return ticker

    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.discover_contracts = discover
    client.request_market_data = market_data
    resolved, _, _, mode = await client.generic_contract_quote(con_id=123, exchange="SMART")

    assert resolved.secType == sec_type
    assert requested == [(sec_type, 1)]
    assert mode == "live"


def test_signed_quotes_require_size_for_nonpositive_values():
    from app.services.products.quote_values import generic_quote_values
    ticker = Ticker()
    ticker.bid, ticker.ask, ticker.last, ticker.close = -1, 0, -3, -1
    values = generic_quote_values(ticker)
    assert all(values[key] is None for key in ('bid', 'ask', 'last', 'close'))
    ticker.bidSize, ticker.askSize, ticker.lastSize = 2, 3, 4
    values = generic_quote_values(ticker)
    assert (values['bid'], values['ask'], values['last']) == (-1, 0, -3)
    assert values['close'] is None


@pytest.mark.asyncio
async def test_generic_quote_rejects_reconnect_between_resolution_and_data():
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    async def discover(query):
        return [ContractDetails(contract=Contract(secType='STK', conId=123))]
    async def data(contract, *, market_data_type, signed_quotes=False):
        client._session_generation += 1
        return Ticker()
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.discover_contracts = discover
    client.request_market_data = data
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.generic_contract_quote(con_id=123, exchange='SMART')


@pytest.mark.asyncio
async def test_generic_quote_exposes_sizes_for_signed_and_zero_prices():
    from types import SimpleNamespace

    ticker = Ticker()
    ticker.bid, ticker.bidSize = -1, 2
    ticker.ask, ticker.askSize = 0, 5
    ticker.last, ticker.lastSize = -3, 4
    ticker.close = -1
    contract = Contract(secType='BOND', conId=123, symbol='BOND', currency='USD', exchange='SMART')
    service = TradingService(Settings(env='test'))
    async def quote(**kwargs):
        return contract, ContractDetails(contract=contract), ticker, 'delayed'
    service._client = SimpleNamespace(generic_contract_quote=quote)

    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange='SMART'))

    assert (result.bid, result.bid_size) == (-1, 2)
    assert (result.ask, result.ask_size) == (0, 5)
    assert (result.last, result.last_size) == (-3, 4)
    assert result.close is None
    assert result.quote_available
    assert result.has_two_sided_market


@pytest.mark.asyncio
async def test_generic_quote_omits_size_when_price_or_size_is_ambiguous():
    from types import SimpleNamespace

    ticker = Ticker()
    ticker.bid, ticker.bidSize = -1, 0
    ticker.ask, ticker.askSize = 5, -1
    ticker.last, ticker.lastSize = 2, 3
    contract = Contract(secType='STK', conId=123, symbol='XYZ', currency='USD', exchange='SMART')
    service = TradingService(Settings(env='test'))
    async def quote(**kwargs):
        return contract, ContractDetails(contract=contract), ticker, 'live'
    service._client = SimpleNamespace(generic_contract_quote=quote)

    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange='SMART'))

    assert result.bid is None and result.bid_size is None
    assert result.ask == 5 and result.ask_size is None
    assert result.last == 2 and result.last_size == 3
    assert not result.has_two_sided_market


@pytest.mark.asyncio
async def test_generic_quote_close_only_is_available_without_two_sided_market():
    from types import SimpleNamespace

    contract = Contract(secType='IND', conId=123, symbol='SPX', currency='USD', exchange='CBOE')
    ticker = Ticker()
    ticker.close = 7000

    async def quote(**kwargs):
        return contract, ContractDetails(contract=contract), ticker, 'delayed'

    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(generic_contract_quote=quote)
    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange='CBOE'))

    assert result.quote_available
    assert result.close == 7000
    assert not result.has_two_sided_market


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
async def test_option_model_sensitivity_uses_broker_multiplier_and_valid_delta(sec_type, multiplier, delta, mode, expected):
    from types import SimpleNamespace
    contract = Contract(secType=sec_type, conId=123, symbol='XYZ', currency='USD', exchange='SMART', multiplier=multiplier)
    ticker = Ticker(bid=1, ask=2, modelGreeks=OptionComputation(tickAttrib=0, delta=delta))
    async def quote(**kwargs): return contract, ContractDetails(contract=contract), ticker, mode
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(generic_contract_quote=quote)
    result = await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange='SMART'))
    if expected is None:
        assert result.model_sensitivity is None
    else:
        value = result.model_sensitivity
        assert value.premium_change_per_underlying_unit_for_one_long_contract == pytest.approx(expected)
        assert value.quote_currency == 'USD' and value.model_delta == delta
        assert 'Not maximum loss' in value.notice and 'freshness' in value.notice


async def test_option_model_sensitivity_requires_currency_and_model_greeks():
    from types import SimpleNamespace
    contract = Contract(secType='OPT', conId=123, multiplier='100', currency='')
    async def quote(**kwargs): return contract, ContractDetails(contract=contract), Ticker(), 'live'
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(generic_contract_quote=quote)
    assert (await service.get_generic_contract_quote(GenericContractQuoteRequest(con_id=123, exchange='SMART'))).model_sensitivity is None


def test_quote_api_requires_read_access():
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings

    contract = Contract(secType='STK', conId=123, symbol='XYZ', currency='USD', exchange='SMART')
    ticker = Ticker()
    ticker.bid, ticker.ask = 1, 2
    async def quote(**kwargs): return contract, ContractDetails(contract=contract), ticker, 'delayed'
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(generic_contract_quote=quote)
    settings = Settings(_env_file=None, env='test', auth_enabled=True, auth_agent_token='read-only-test-token')
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as http:
        assert http.post('/trading/contracts/quote', json={'con_id': 123, 'exchange': 'SMART'}).status_code == 401
        response = http.post('/trading/contracts/quote', json={'con_id': 123, 'exchange': 'SMART'},
                             headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200
    assert response.json()['data_mode'] == 'delayed'
    assert response.json()['has_two_sided_market'] is True
    assert 'freshness' in response.json()['notice']


@pytest.mark.asyncio
async def test_generic_quote_rest_route_uses_complete_quote_deadline(monkeypatch):
    from app.api.routes import trading as routes

    settings = Settings(env='test', ib_connect_timeout_seconds=11, ib_request_timeout_seconds=13,
                       ib_market_data_timeout_seconds=2)
    service = TradingService(settings)
    expected = service.quote_total_timeout_seconds
    result = object()
    async def quote(_query): return result
    service.get_generic_contract_quote = quote
    observed = {}
    async def bounded(coro, *, seconds):
        observed['seconds'] = seconds
        return await coro
    monkeypatch.setattr(routes, '_with_market_data_timeout', bounded)

    response = await routes.generic_contract_quote(
        GenericContractQuoteRequest(con_id=123, exchange='SMART'), service, object())

    assert response is result
    assert observed['seconds'] == expected


@pytest.mark.asyncio
async def test_generic_quote_mcp_uses_complete_quote_deadline(monkeypatch):
    from contextlib import asynccontextmanager
    from app import mcp_server

    settings = Settings(env='test', ib_connect_timeout_seconds=11, ib_request_timeout_seconds=13,
                       ib_market_data_timeout_seconds=2)
    service = TradingService(settings)
    expected = service.quote_total_timeout_seconds
    result = object()
    async def quote(_query): return result
    service.get_generic_contract_quote = quote
    @asynccontextmanager
    async def current_service(): yield service
    observed = {}
    async def bounded(coro, *, seconds=None):
        observed['seconds'] = seconds
        return await coro
    monkeypatch.setattr(mcp_server, 'current_trading_service', current_service)
    monkeypatch.setattr(mcp_server, 'require_mcp_scopes', lambda _scopes: None)
    monkeypatch.setattr(mcp_server, '_with_market_data_timeout', bounded)

    response = await mcp_server.generic_contract_quote(
        GenericContractQuoteRequest(con_id=123, exchange='SMART'))

    assert response is result
    assert observed['seconds'] == expected


def test_quote_timeout_cannot_be_infinite():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        Settings(env='test', ib_market_data_timeout_seconds=float('inf'))
