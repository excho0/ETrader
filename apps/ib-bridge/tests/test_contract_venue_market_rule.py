from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ib_async import PriceIncrement
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import ContractVenueMarketRuleRequest
from app.services.market_rule_observer import MarketRuleObservation
from app.services.trading import TradingService


def make_service(*, venues="SMART,NYSE,ARCA", rules="26,27,28", sec_type="STK", scenario="normal"):
    service = TradingService(Settings(env="test"))
    client = SimpleNamespace(_session_generation=1, ib=object(), sent=[])
    client.is_connected = lambda: True

    async def ensure():
        pass

    async def discover(query):
        assert query.con_id == 123 and query.exchange == "NYSE"
        if scenario == "session_discovery":
            client._session_generation += 1
        if scenario == "client_discovery":
            client.ib = object()
        contract = SimpleNamespace(
            conId=124 if scenario == "wrong_conid" else 123,
            secType=sec_type,
            symbol="ABC",
            currency="USD",
        )
        item = SimpleNamespace(contract=contract, validExchanges=venues, marketRuleIds=rules)
        return [item, item] if scenario == "ambiguous" else [] if scenario == "missing" else [item]

    async def market_rule(rule_id):
        client.sent.append(rule_id)
        if scenario == "session_rule":
            client._session_generation += 1
        if scenario == "client_rule":
            client.ib = object()
        rows = (
            () if scenario == "empty_bands" else (PriceIncrement(0, 0.01), PriceIncrement(1, 0.05))
        )
        return MarketRuleObservation(
            increments=rows, observed_at=datetime.now(UTC), from_cache=scenario == "cached"
        )

    client.ensure_connected, client.discover_contracts, client.market_rule = (
        ensure,
        discover,
        market_rule,
    )
    service._client = client
    return service, client


def query():
    return ContractVenueMarketRuleRequest(con_id=123, exchange="nyse")


@pytest.mark.parametrize(
    "sec_type", ["STK", "OPT", "FOP", "FUT", "BOND", "CASH", "IND", "CFD", "CRYPTO", "WAR"]
)
async def test_resolves_exact_venue_rule_for_different_contract_types(sec_type):
    service, client = make_service(sec_type=sec_type)
    result = await service.resolve_contract_venue_market_rule(query())
    assert result.con_id == 123 and result.sec_type == sec_type and result.exchange == "NYSE"
    assert result.status == "available" and result.market_rule_id == 27 and client.sent == [27]
    assert [(item.low_edge, item.increment) for item in result.increments] == [(0, 0.01), (1, 0.05)]
    assert result.observed_at.tzinfo is not None and result.from_cache is False
    assert not result.authorizes_execution
    assert "do not" in result.notice and "authorize" in result.notice


@pytest.mark.parametrize(
    ("venues", "rules", "status"),
    [
        ("SMART,ARCA", "26,28", "venue_unavailable"),
        ("SMART,NYSE", "26,", "rule_unavailable"),
        ("", "", "rule_unavailable"),
    ],
)
async def test_absent_mapping_is_explicit_and_never_requests_a_rule(venues, rules, status):
    service, client = make_service(venues=venues, rules=rules)
    result = await service.resolve_contract_venue_market_rule(query())
    assert result.status == status and result.market_rule_id is None and not result.increments
    assert result.observed_at is None and result.from_cache is None and not client.sent


@pytest.mark.parametrize(
    ("venues", "rules"),
    [
        ("SMART,NYSE", "26"),
        ("SMART,NYSE,NYSE", "26,27,28"),
        ("SMART,,NYSE", "26,27,28"),
        ("SMART,NY SE", "26,27"),
        ("SMART,NYSE", "26,0"),
        ("SMART,NYSE", "26,2147483647"),
        ("SMART,NYSE", "26,abc"),
        ("SMART,NYSE", "26,１２"),
    ],
)
async def test_ambiguous_or_invalid_mapping_fails_closed(venues, rules):
    service, client = make_service(venues=venues, rules=rules)
    with pytest.raises(TradingValidationError):
        await service.resolve_contract_venue_market_rule(query())
    assert not client.sent


@pytest.mark.parametrize(
    "scenario",
    [
        "missing",
        "ambiguous",
        "wrong_conid",
        "session_discovery",
        "client_discovery",
        "session_rule",
        "client_rule",
    ],
)
async def test_ambiguous_contract_or_session_change_fails_closed(scenario):
    service, _ = make_service(scenario=scenario)
    with pytest.raises(TradingValidationError):
        await service.resolve_contract_venue_market_rule(query())


async def test_combo_cannot_be_identified_by_shared_contract_id_alone():
    service, client = make_service(sec_type="BAG")
    with pytest.raises(TradingValidationError, match="explicit leg identity"):
        await service.resolve_contract_venue_market_rule(query())
    assert not client.sent


async def test_unavailable_bands_and_cached_source_are_explicit():
    service, _ = make_service(scenario="empty_bands")
    result = await service.resolve_contract_venue_market_rule(query())
    assert (
        result.status == "bands_unavailable"
        and result.market_rule_id == 27
        and not result.increments
    )
    service, _ = make_service(scenario="cached")
    assert (await service.resolve_contract_venue_market_rule(query())).from_cache is True


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(con_id=True, exchange="NYSE"),
        dict(con_id=0, exchange="NYSE"),
        dict(con_id=123, exchange=""),
        dict(con_id=123, exchange="NY SE"),
        dict(con_id=123, exchange="NYSE", extra=True),
    ],
)
def test_request_requires_explicit_contract_and_venue(kwargs):
    with pytest.raises(ValidationError):
        ContractVenueMarketRuleRequest(**kwargs)


def test_http_endpoint_requires_read_scope_and_exposes_informational_status():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings

    service, _ = make_service()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(
        env="test",
        auth_enabled=True,
        auth_agent_token="agent-test-token",
        auth_execute_token="execution-test-token",
    )
    with TestClient(app) as http:
        body = {"con_id": 123, "exchange": "NYSE", "reference_price": "1.00"}
        assert http.post("/trading/contracts/market-rules/resolve", json=body).status_code == 401
        result = http.post(
            "/trading/contracts/market-rules/resolve",
            json=body,
            headers={"Authorization": "Bearer agent-test-token"},
        )
        assert result.status_code == 200 and result.json()["market_rule_id"] == 27
        assert (
            result.json()["band_selection"] == "selected"
            and result.json()["selected_band"]["low_edge"] == 1
        )
        assert result.json()["reference_price"] == "1.00"
        assert "authorize" in result.json()["notice"]


async def test_mcp_tool_requires_read_scope_and_returns_informational_result(monkeypatch):
    from contextlib import asynccontextmanager
    from app import mcp_server
    from app.core.security import READ_SCOPE

    service, _ = make_service()
    scopes = []

    @asynccontextmanager
    async def context():
        yield service

    monkeypatch.setattr(mcp_server, "require_mcp_scopes", lambda scope: scopes.append(scope))
    monkeypatch.setattr(mcp_server, "current_trading_service", context)
    result = await mcp_server.resolve_contract_venue_market_rule(query())
    assert (
        scopes == [READ_SCOPE] and result.market_rule_id == 27 and not result.authorizes_execution
    )


@pytest.mark.parametrize(
    ("price", "selection", "edge", "increment"),
    [
        ("0", "selected", 0, 0.01),
        ("0.999999999999999999", "selected", 0, 0.01),
        ("1", "selected", 1, 0.05),
        ("1.000000000000000001", "selected", 1, 0.05),
        ("-0.01", "below_first_band", None, None),
    ],
)
async def test_reference_price_selects_reported_band_without_validating_price(
    price, selection, edge, increment
):
    service, _ = make_service()
    result = await service.resolve_contract_venue_market_rule(
        ContractVenueMarketRuleRequest(con_id=123, exchange="NYSE", reference_price=price)
    )
    assert result.band_selection == selection and str(result.reference_price) == price
    assert (result.selected_band.low_edge if result.selected_band else None) == edge
    assert (result.selected_band.increment if result.selected_band else None) == increment
    assert not result.authorizes_execution and "do not validate" in result.notice


@pytest.mark.parametrize(
    "price", [True, "NaN", "Infinity", "-Infinity", "1e100", "-1e100", "1" * 129]
)
def test_invalid_reference_price_is_rejected(price):
    with pytest.raises(ValidationError):
        ContractVenueMarketRuleRequest(con_id=123, exchange="NYSE", reference_price=price)


async def test_unavailable_rule_has_explicit_unavailable_band_selection():
    service, _ = make_service(scenario="empty_bands")
    result = await service.resolve_contract_venue_market_rule(
        ContractVenueMarketRuleRequest(con_id=123, exchange="NYSE", reference_price="1")
    )
    assert result.status == "bands_unavailable" and result.band_selection == "unavailable"
    assert result.selected_band is None and not result.authorizes_execution


async def test_missing_venue_cannot_return_a_selected_band():
    service, _ = make_service(venues="SMART,ARCA", rules="26,28")
    result = await service.resolve_contract_venue_market_rule(
        ContractVenueMarketRuleRequest(con_id=123, exchange="NYSE", reference_price="1")
    )
    assert result.status == "venue_unavailable" and result.band_selection == "unavailable"
    assert result.selected_band is None and not result.authorizes_execution


@pytest.mark.parametrize('minimum,increment,expected', [
    ('0.01', '0.01', ('0.01', '0.01')), (0, float('nan'), (None, None)),
    (True, '1e200', (None, None)),
])
async def test_broker_size_constraints_are_informational(minimum, increment, expected):
    from decimal import Decimal

    service, client = make_service()
    discover = client.discover_contracts

    async def with_sizes(query):
        rows = await discover(query)
        rows[0].minSize, rows[0].sizeIncrement = minimum, increment
        return rows

    client.discover_contracts = with_sizes
    result = await service.resolve_contract_venue_market_rule(query())
    assert (result.min_size, result.size_increment) == tuple(Decimal(v) if v else None for v in expected)
    assert not result.authorizes_execution


@pytest.mark.parametrize('quantity,meets,grid', [('0.005', False, None), ('0.01', True, True),
                                                ('0.03', True, True), ('0.025', True, False)])
async def test_reference_quantity_observation(quantity, meets, grid):
    service, client = make_service()
    discover = client.discover_contracts

    async def with_sizes(query):
        rows = await discover(query)
        rows[0].minSize, rows[0].sizeIncrement = '0.01', '0.01'
        return rows

    client.discover_contracts = with_sizes
    result = await service.resolve_contract_venue_market_rule(
        ContractVenueMarketRuleRequest(con_id=123, exchange='NYSE', reference_quantity=quantity))
    assert result.quantity_meets_minimum is meets and result.reference_quantity_on_grid is grid
    assert not result.authorizes_execution


@pytest.mark.parametrize('quantity', [True, 0, -1, 'NaN', 'Infinity'])
def test_invalid_reference_quantity(quantity):
    with pytest.raises(ValidationError):
        ContractVenueMarketRuleRequest(con_id=123, exchange='NYSE', reference_quantity=quantity)


async def test_minimum_size_is_not_assumed_to_be_quantity_grid_origin():
    service, client = make_service()
    discover = client.discover_contracts

    async def with_sizes(query):
        rows = await discover(query)
        rows[0].minSize, rows[0].sizeIncrement = '0.015', '0.01'
        return rows

    client.discover_contracts = with_sizes
    result = await service.resolve_contract_venue_market_rule(
        ContractVenueMarketRuleRequest(con_id=123, exchange='NYSE', reference_quantity='0.025'))
    assert result.quantity_meets_minimum is True
    assert result.reference_quantity_on_grid is None
    assert not result.authorizes_execution
