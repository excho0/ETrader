import ast
import inspect
import textwrap

import pytest
from ib_async import Contract, ContractDetails, Ticker
from pydantic import ValidationError

from app.core.config import Settings
from app.models.trading import ComboQuoteRequest
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def ib_async_factory_types():
    tree = ast.parse(textwrap.dedent(inspect.getsource(Contract.create)))
    factory_maps = [node.func.value for node in ast.walk(tree)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == 'get' and isinstance(node.func.value, ast.Dict)]
    assert len(factory_maps) == 1, 'ib_async Contract.create mapping changed; review combo quote coverage'
    return {key.value for key in factory_maps[0].keys
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value}


def request():
    return ComboQuoteRequest(symbol='SPY', currency='usd', exchange='smart', legs=[
        {'con_id': 10, 'ratio': 1, 'action': 'BUY', 'exchange': 'smart'},
        {'con_id': 20, 'ratio': 2, 'action': 'SELL', 'exchange': 'smart'},
    ])


def qualify(client):
    async def discover(query):
        return [ContractDetails(contract=Contract(
            conId=query.con_id, secType='STK', symbol=f'LEG{query.con_id}', currency='USD', exchange='SMART'))]
    client.discover_contracts = discover


@pytest.mark.asyncio
async def test_combo_quote_preserves_leg_identity_and_signed_sized_prices():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    qualify(client)
    calls = []
    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        calls.append((contract, market_data_type, signed_quotes, require_sized_sides))
        ticker = Ticker(marketDataType=market_data_type)
        ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = -1, 3, 0, 5
        return ticker
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    result = await service.get_combo_quote(request())
    assert result.quote_available and result.bid == -1 and result.ask == 0
    assert result.bid_size == 3 and result.ask_size == 5 and result.data_mode == 'live'
    contract, mode, signed, sized = calls[0]
    assert signed and sized and mode == 1 and contract.secType == 'BAG'
    assert [(leg.conId, leg.ratio, leg.action, leg.exchange) for leg in contract.comboLegs] == [
        (10, 1, 'BUY', 'SMART'), (20, 2, 'SELL', 'SMART')]
    assert [leg.con_id for leg in result.legs] == [10, 20]
    assert [leg.sec_type for leg in result.legs] == ['STK', 'STK']
    assert [leg.symbol for leg in result.legs] == ['LEG10', 'LEG20']
    assert 'freshness' in result.notice


@pytest.mark.asyncio
async def test_combo_quote_fallback_and_unsized_sentinel():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    qualify(client)
    calls = []
    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        calls.append(market_data_type)
        ticker = Ticker(marketDataType=market_data_type)
        ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = -1, 0, 0, 0
        return ticker
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    result = await service.get_combo_quote(request())
    assert calls == [1, 3, 1, 3, 1, 3] and not result.quote_available
    assert result.bid is None and result.ask is None and result.data_mode == 'unavailable'
    assert result.availability_note
    assert result.representation == 'independent_leg_quotes'
    assert 'no combo price is derived' in result.notice
    assert [quote.con_id for quote in result.leg_quotes] == [10, 20]
    assert all(not quote.quote_available and quote.data_mode == 'unavailable' for quote in result.leg_quotes)


@pytest.mark.asyncio
async def test_combo_quote_returns_independent_leg_observations_without_aggregate_price():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    qualify(client)
    calls = []
    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        calls.append((contract.secType, contract.conId, market_data_type))
        ticker = Ticker(marketDataType=market_data_type)
        if contract.secType == 'STK':
            ticker.bid, ticker.bidSize = contract.conId / 10, 2
        return ticker
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client

    result = await service.get_combo_quote(request())

    assert not result.quote_available and result.bid is None and result.ask is None
    assert result.representation == 'independent_leg_quotes'
    assert [(quote.con_id, quote.bid, quote.bid_size, quote.data_mode)
            for quote in result.leg_quotes] == [(10, 1, 2, 'live'), (20, 2, 2, 'live')]
    assert calls == [('BAG', 0, 1), ('BAG', 0, 3), ('STK', 10, 1), ('STK', 20, 1)]


def test_combo_quote_requires_explicit_valid_legs():
    with pytest.raises(ValidationError):
        ComboQuoteRequest(symbol='SPY', currency='USD', exchange='SMART', legs=[])
    with pytest.raises(ValidationError):
        ComboQuoteRequest(symbol='SPY', currency='USD', exchange='SMART', legs=[
            {'con_id': 10, 'ratio': 1, 'action': 'BUY', 'exchange': 'SMART'},
            {'con_id': 20, 'ratio': 0, 'action': 'SELL', 'exchange': 'SMART'}])
    with pytest.raises(ValidationError, match='supplied together'):
        ComboQuoteRequest(**(request().model_dump() | {'preview_action': 'BUY'}))


@pytest.mark.parametrize(('combo_action', 'expected'), [
    ('BUY', [3, -6]),
    ('SELL', [-3, 6]),
])
@pytest.mark.asyncio
async def test_combo_fill_preview_models_full_and_single_leg_partial_fill_scenarios(combo_action, expected):
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    qualify(client)
    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        ticker = Ticker(marketDataType=market_data_type)
        ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = 1, 10, 2, 10
        return ticker
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    query = request().model_copy(update={'preview_action': combo_action, 'preview_quantity': 3})

    result = await service.get_combo_quote(query)

    preview = result.fill_risk_preview
    assert preview is not None and not preview.authorizes_execution
    assert preview.routing_guarantee == 'unverified'
    assert [leg.signed_quantity for leg in preview.scenarios[0].legs] == expected
    assert [scenario.scenario for scenario in preview.scenarios] == [
        'all_legs_fill', 'one_leg_fills_alone', 'one_leg_fills_alone']
    assert [scenario.filled_leg_con_ids for scenario in preview.scenarios] == [[10, 20], [10], [20]]
    assert [[leg.signed_quantity for leg in scenario.legs] for scenario in preview.scenarios[1:]] == [
        [expected[0], 0], [0, expected[1]]]


@pytest.mark.asyncio
async def test_combo_fill_preview_enumerates_every_non_empty_leg_subset():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    qualify(client)
    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        ticker = Ticker(marketDataType=market_data_type)
        ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = 1, 10, 2, 10
        return ticker
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    query = ComboQuoteRequest(**(request().model_dump() | {
        'legs': [
            {'con_id': 10, 'ratio': 1, 'action': 'BUY', 'exchange': 'SMART'},
            {'con_id': 20, 'ratio': 1, 'action': 'SELL', 'exchange': 'SMART'},
            {'con_id': 30, 'ratio': 1, 'action': 'BUY', 'exchange': 'SMART'},
        ],
        'preview_action': 'BUY',
        'preview_quantity': 2,
    }))

    result = await service.get_combo_quote(query)

    preview = result.fill_risk_preview
    assert preview is not None
    assert len(preview.scenarios) == 2 ** len(query.legs) - 1
    assert [scenario.scenario for scenario in preview.scenarios] == [
        'all_legs_fill', 'one_leg_fills_alone', 'one_leg_fills_alone',
        'multiple_legs_fill_subset', 'one_leg_fills_alone',
        'multiple_legs_fill_subset', 'multiple_legs_fill_subset',
    ]
    assert [scenario.filled_leg_con_ids for scenario in preview.scenarios] == [
        [10, 20, 30], [10], [20], [10, 20], [30], [10, 30], [20, 30],
    ]
    assert [[leg.signed_quantity for leg in scenario.legs] for scenario in preview.scenarios] == [
        [2, -2, 2], [2, 0, 0], [0, -2, 0], [2, -2, 0],
        [0, 0, 2], [2, 0, 2], [0, -2, 2],
    ]


@pytest.mark.parametrize(('combo_action', 'expected_prices'), [
    ('BUY', [-0.5, 2.0, -2.5]),
    ('SELL', [-1.5, 1.5, -3.0]),
])
@pytest.mark.asyncio
async def test_combo_fill_preview_estimates_each_live_sized_leg_subset(combo_action, expected_prices):
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True

    async def discover(query):
        return [ContractDetails(contract=Contract(
            conId=query.con_id, secType='OPT', symbol=f'LEG{query.con_id}', currency='USD',
            exchange='SMART', multiplier='100'))]
    client.discover_contracts = discover

    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        ticker = Ticker(marketDataType=market_data_type)
        if contract.secType == 'OPT':
            if contract.conId == 10:
                ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = 1.5, 10, 2.0, 10
            else:
                ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = 1.25, 10, 1.5, 10
        return ticker
    client.request_market_data = data

    service = TradingService(Settings(env='test'))
    service._client = client
    query = ComboQuoteRequest(**(request().model_dump() | {
        'legs': [
            {'con_id': 10, 'ratio': 1, 'action': 'BUY', 'exchange': 'SMART'},
            {'con_id': 20, 'ratio': 2, 'action': 'SELL', 'exchange': 'SMART'},
        ],
        'preview_action': combo_action,
        'preview_quantity': 3,
    }))

    result = await service.get_combo_quote(query)

    preview = result.fill_risk_preview
    assert preview is not None and not preview.authorizes_execution
    assert result.representation == 'independent_leg_quotes'
    assert [scenario.estimated_net_price for scenario in preview.scenarios] == expected_prices
    assert all(scenario.estimated_price_currency == 'USD' for scenario in preview.scenarios)
    assert all(scenario.estimated_common_multiplier == 100 for scenario in preview.scenarios)


@pytest.mark.parametrize(('second_multiplier', 'second_currency', 'expected_second_leg_price'), [
    ('100', 'USD', -2.0),
    ('50', 'USD', None),
    ('100', 'EUR', None),
])
@pytest.mark.asyncio
async def test_combo_fill_price_estimate_fails_closed_on_insufficient_size_or_mixed_multiplier(
    second_multiplier, second_currency, expected_second_leg_price,
):
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True

    async def discover(query):
        multiplier = '100' if query.con_id == 10 else second_multiplier
        return [ContractDetails(contract=Contract(
            conId=query.con_id, secType='OPT', symbol=f'LEG{query.con_id}', currency=(
                'USD' if query.con_id == 10 else second_currency),
            exchange='SMART', multiplier=multiplier))]
    client.discover_contracts = discover

    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        ticker = Ticker(marketDataType=market_data_type)
        if contract.secType == 'OPT':
            ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = 1, 10, 2, 2
        return ticker
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    query = ComboQuoteRequest(**(request().model_dump() | {
        'legs': [
            {'con_id': 10, 'ratio': 1, 'action': 'BUY', 'exchange': 'SMART'},
            {'con_id': 20, 'ratio': 2, 'action': 'SELL', 'exchange': 'SMART'},
        ],
        'preview_action': 'BUY',
        'preview_quantity': 3,
    }))

    result = await service.get_combo_quote(query)

    preview = result.fill_risk_preview
    assert preview is not None
    assert preview.scenarios[0].estimated_net_price is None
    assert preview.scenarios[0].estimated_price_currency is None
    assert preview.scenarios[1].estimated_net_price is None
    assert preview.scenarios[2].estimated_net_price == expected_second_leg_price
    assert preview.scenarios[2].estimated_common_multiplier == (100 if expected_second_leg_price is not None else None)


@pytest.mark.asyncio
async def test_combo_fill_price_estimate_omits_delayed_leg_quotes():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    qualify(client)

    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        ticker = Ticker(marketDataType=3 if contract.secType == 'STK' else market_data_type)
        if contract.secType == 'STK':
            ticker.bid, ticker.bidSize, ticker.ask, ticker.askSize = 1, 10, 2, 10
        return ticker
    client.request_market_data = data
    service = TradingService(Settings(env='test'))
    service._client = client
    query = ComboQuoteRequest(**(request().model_dump() | {
        'preview_action': 'BUY', 'preview_quantity': 1,
    }))

    result = await service.get_combo_quote(query)

    assert result.leg_quotes and all(quote.data_mode == 'delayed' for quote in result.leg_quotes)
    assert result.fill_risk_preview is not None
    assert all(scenario.estimated_net_price is None for scenario in result.fill_risk_preview.scenarios)


def test_combo_quote_rejects_non_finite_or_non_positive_preview_quantity():
    with pytest.raises(ValidationError):
        ComboQuoteRequest(**(request().model_dump() | {'preview_action': 'BUY', 'preview_quantity': 0}))


@pytest.mark.asyncio
async def test_combo_quote_rejects_reconnect():
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    async def data(contract, *, market_data_type, signed_quotes, require_sized_sides):
        client._session_generation += 1
        return Ticker()
    client.ensure_connected = connected
    client.is_connected = lambda: True
    qualify(client)
    client.request_market_data = data
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.combo_contract_quote(request())


@pytest.mark.parametrize('sec_type', sorted(ib_async_factory_types() - {'BAG', 'CONTFUT', 'NEWS'}))
@pytest.mark.asyncio
async def test_combo_quote_keeps_open_world_support_for_individual_factory_types(sec_type):
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    async def discover(query):
        return [ContractDetails(contract=Contract(conId=query.con_id, secType=sec_type,
                                                   symbol='ABC', currency='USD', exchange='SMART'))]
    client.discover_contracts = discover
    async def data(*args, **kwargs):
        ticker = Ticker()
        ticker.bid, ticker.bidSize = 1, 1
        return ticker
    client.request_market_data = data

    _, _, _, _, resolved, leg_quotes = await client.combo_contract_quote(request())
    assert [leg.secType for leg in resolved] == [sec_type, sec_type]
    assert leg_quotes == []


@pytest.mark.parametrize('sec_type', ['BAG', 'CONTFUT', 'FUT+CONTFUT', 'NEWS'])
@pytest.mark.asyncio
async def test_combo_quote_rejects_non_individual_leg_types_before_market_data(sec_type):
    from app.core.errors import TradingValidationError

    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    async def discover(query):
        return [ContractDetails(contract=Contract(conId=query.con_id, secType=sec_type,
                                                   symbol='ABC', currency='USD'))]
    client.discover_contracts = discover
    calls = []
    async def data(*args, **kwargs): calls.append(True)
    client.request_market_data = data
    with pytest.raises(TradingValidationError, match='not an individual'):
        await client.combo_contract_quote(request())
    assert not calls


@pytest.mark.asyncio
async def test_combo_subscription_waits_for_sized_side_after_close():
    import asyncio
    from types import SimpleNamespace
    from eventkit import Event
    from ib_async import Contract, Ticker

    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.6))
    contract = Contract(secType='BAG', symbol='SPY', exchange='SMART', currency='USD')
    ticker = Ticker(contract=contract, close=9.0)
    wrapper = SimpleNamespace(tickers={}, ticker2ReqId={'mktData': {ticker: 7}})
    async def emit():
        await asyncio.sleep(0.03)
        ticker.bid, ticker.bidSize = -1.25, 3
        ticker.ticks = [SimpleNamespace(tickType=66, price=-1.25)]
        ticker.updateEvent.emit(ticker)
    def subscribe(*_):
        asyncio.create_task(emit())
        return ticker
    client._ib = SimpleNamespace(errorEvent=Event(), wrapper=wrapper, reqMarketDataType=lambda _: None,
                                 reqMktData=subscribe, cancelMktData=lambda _: None)
    async def connected(): pass
    client.ensure_connected = connected
    result = await client.request_market_data(contract, market_data_type=3, signed_quotes=True,
                                              require_sized_sides=True)
    assert result.bid == -1.25 and result.bidSize == 3
    assert len(ticker.updateEvent) == 0


def test_combo_quote_api_requires_read_scope():
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings
    from ib_async import Contract, Ticker

    contract = Contract(secType='BAG', symbol='SPY', currency='USD', exchange='SMART')
    async def quote(query):
        ticker = Ticker()
        ticker.bid, ticker.bidSize = -1, 2
        legs = [Contract(secType='STK', conId=leg.con_id, symbol=f'LEG{leg.con_id}', currency='USD')
                for leg in query.legs]
        return contract, ticker, 'delayed', None, legs, []
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(combo_contract_quote=quote)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, env='test', auth_enabled=True,
                                                               auth_agent_token='read-only-test-token')
    payload = request().model_dump() | {'preview_action': 'BUY', 'preview_quantity': 3}
    with TestClient(app) as http:
        assert http.post('/trading/contracts/combo-quote', json=payload).status_code == 401
        response = http.post('/trading/contracts/combo-quote', json=payload,
                             headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200
    assert response.json()['bid'] == -1 and response.json()['bid_size'] == 2
    assert response.json()['data_mode'] == 'delayed'
    assert response.json()['fill_risk_preview']['routing_guarantee'] == 'unverified'
    assert [leg['signed_quantity'] for leg in response.json()['fill_risk_preview']['scenarios'][0]['legs']] == [3, -6]
