import ast
import inspect
import textwrap

import pytest
from ib_async import Contract
from pydantic import ValidationError

from app.services.products.capabilities import contract_capabilities


def test_matrix_reflects_current_paths_and_blocks_execution():
    response = contract_capabilities()
    rows = {item.sec_type: item for item in response.products}
    assert len(rows) == len(response.products)
    assert {'STK', 'CASH', 'OPT', 'FUT', 'FOP', 'BOND', 'BAG', 'CONTFUT'} <= rows.keys()
    assert all(row.live_execution == row.paper_execution == 'blocked' for row in rows.values())
    assert rows['STK'].paper_order_adapter == rows['CASH'].paper_order_adapter == 'conditional'
    assert rows['STK'].guarded_paper_execution == rows['CASH'].guarded_paper_execution == 'blocked'
    assert all(row.paper_order_adapter == 'unsupported' for key, row in rows.items() if key not in {'STK', 'CASH'})
    assert rows['STK'].paper_margin_preview == 'experimental_paper_opt_in'
    assert rows['BAG'].paper_margin_preview == 'unsupported'
    assert rows['IND'].paper_margin_preview == 'experimental_paper_opt_in'
    assert rows['EVENT'].discovery == 'conditional'
    assert rows['EVENT'].generic_quote == rows['EVENT'].risk_preview == 'unsupported'
    assert rows['EC'].discovery == rows['EC'].generic_quote == rows['EC'].generic_history == 'conditional'
    assert rows['EC'].generic_position_pnl == rows['EC'].portfolio_read == 'conditional'
    assert rows['EC'].open_orders_read == rows['EC'].risk_preview == 'conditional'
    assert rows['EC'].paper_margin_preview == 'experimental_paper_opt_in'
    assert rows['EC'].paper_order_adapter == 'unsupported'
    assert rows['EC'].guarded_paper_execution == 'unsupported'
    assert all(row.paper_execution == row.live_execution == 'blocked' for row in (rows['EVENT'], rows['EC']))
    assert any('maps to OPT on ForecastEx' in note
               and 'FOP on CME venues' in note for note in rows['EVENT'].notes)
    assert rows['STK'].risk_preview == 'estimate_only' and rows['OPT'].risk_preview == 'conditional'
    assert any('up to 32 unique OPT positions' in note
               and 'missing, ambiguous, or over-limit classification suppresses' in note
               for note in rows['OPT'].notes)
    assert any('up to 32 unique FOP positions' in note
               and 'missing, ambiguous, or over-limit classification suppresses' in note
               for note in rows['FOP'].notes)
    assert rows['FUT'].risk_preview == rows['FOP'].risk_preview == 'conditional'
    assert any('gross-notional proxy' in note for note in rows['FUT'].notes)
    assert rows['WAR'].risk_preview == 'conditional'
    assert rows['CFD'].risk_preview == 'conditional'
    assert rows['IND'].risk_preview == 'conditional'
    assert any('Index level is not treated as contract notional' in note for note in rows['IND'].notes)
    assert rows['CRYPTO'].risk_preview == 'conditional'
    assert any('listing exchange' in note for note in rows['CRYPTO'].notes)
    assert rows['FUND'].risk_preview == 'conditional'
    assert any('broker-reported position market value' in note for note in rows['FUND'].notes)
    assert rows['BOND'].risk_preview == 'conditional'
    assert any('does not infer face value' in note for note in rows['BOND'].notes)
    assert rows['CMDTY'].risk_preview == 'conditional'
    assert any('spot commodity' in note for note in rows['CMDTY'].notes)
    assert rows['IOPT'].risk_preview == 'conditional'
    assert any('broker-reported market value' in note and 'Short IOPT downside' in note for note in rows['IOPT'].notes)
    assert rows['NEWS'].discovery == 'conditional'
    assert rows['NEWS'].generic_quote == rows['NEWS'].generic_history == 'unsupported'
    assert rows['NEWS'].generic_position_pnl == rows['NEWS'].portfolio_read == 'unsupported'
    assert rows['NEWS'].open_orders_read == rows['NEWS'].paper_margin_preview == 'unsupported'
    assert rows['OPT'].option_greeks == 'conditional'
    assert rows['BAG'].explicit_combo_quote == 'conditional'
    assert rows['BAG'].generic_quote == rows['BAG'].generic_history == rows['BAG'].generic_position_pnl == 'unsupported'
    assert rows['BAG'].explicit_combo_history == 'conditional'
    assert rows['CONTFUT'].generic_quote == rows['CONTFUT'].generic_position_pnl == 'unsupported'
    assert 'not established' in response.notice or 'not verified' in response.notice
    assert 'running deployment may differ' in response.notice


def test_capability_inventory_covers_every_ib_async_contract_factory_type():
    tree = ast.parse(textwrap.dedent(inspect.getsource(Contract.create)))
    factory_maps = [
        node.func.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and isinstance(node.func.value, ast.Dict)
    ]
    assert len(factory_maps) == 1, "ib_async Contract.create mapping changed; review the inventory test"
    factory_types = {
        key.value
        for key in factory_maps[0].keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value
    }
    matrix_types = {item.sec_type for item in contract_capabilities().products}
    assert factory_types == matrix_types, (
        f"Capability inventory differs from ib_async types; missing={sorted(factory_types - matrix_types)}, "
        f"not broker SecTypes={sorted(matrix_types - factory_types)}"
    )


def test_event_constructor_selector_and_returned_ec_type_have_distinct_capabilities():
    event_selector = contract_capabilities("EVENT").products[0]
    assert "not a TWS security type" in event_selector.notes[0]
    assert event_selector.discovery == "conditional"
    assert event_selector.generic_quote == "unsupported"
    assert event_selector.generic_history == event_selector.generic_position_pnl == "unsupported"
    assert event_selector.paper_execution == event_selector.live_execution == "blocked"

    returned_event = contract_capabilities("EC").products[0]
    assert "discovery alias for CME event contracts" in returned_event.notes[0]
    assert returned_event.discovery == returned_event.generic_quote == "conditional"
    assert returned_event.generic_history == returned_event.generic_position_pnl == "conditional"
    assert returned_event.portfolio_read == returned_event.open_orders_read == "conditional"
    assert returned_event.risk_preview == "conditional"
    assert returned_event.paper_order_adapter == "unsupported"
    assert returned_event.paper_execution == returned_event.live_execution == "blocked"


def test_event_discovery_uses_canonical_tws_security_types():
    from app.models.trading import ContractDiscoveryRequest

    assert ContractDiscoveryRequest(sec_type="EVENT", exchange="FORECASTX", con_id=123).tws_sec_type == "OPT"
    assert ContractDiscoveryRequest(sec_type="EVENT", exchange="KALSHI", con_id=123).tws_sec_type == "OPT"
    assert ContractDiscoveryRequest(sec_type="EVENT", exchange="CME", symbol="ES", trading_class="ECES").tws_sec_type == "FOP"
    assert ContractDiscoveryRequest(sec_type="EC", exchange="CBOT", local_symbol="ECZ6").tws_sec_type == "FOP"
    for kwargs in (
        {"sec_type": "EVENT", "con_id": 123},
        {"sec_type": "EVENT", "exchange": "NYSE", "con_id": 123},
        {"sec_type": "EC", "exchange": "FORECASTX", "con_id": 123},
        {"sec_type": "EC", "exchange": "CME", "trading_class": "ES"},
        {"sec_type": "EC", "exchange": "CME", "symbol": "ES"},
    ):
        with pytest.raises(ValidationError):
            ContractDiscoveryRequest(**kwargs)
    # A broker-returned EC position can still be resolved with the generic
    # conId path, which does not send the non-canonical EC secType back to TWS.
    assert ContractDiscoveryRequest(con_id=123).sec_type == ""
    forecast = ContractDiscoveryRequest(
        sec_type="OPT", symbol="GCE", exchange="FORECASTX", currency="USD",
        expiry="20261231", right="C", strike=40500,
    )
    assert forecast.sec_type == "OPT" and forecast.exchange == "FORECASTX"
    cme = ContractDiscoveryRequest(
        sec_type="FOP", con_id=123, exchange="CME", trading_class="ECES",
    )
    assert cme.sec_type == "FOP" and cme.trading_class == "ECES"


def test_event_alias_results_are_filtered_to_event_contracts():
    from types import SimpleNamespace

    from app.core.event_contracts import is_event_contract

    assert is_event_contract(SimpleNamespace(secType="OPT", exchange="FORECASTX"))
    assert is_event_contract(SimpleNamespace(secType="FOP", exchange="CME", tradingClass="ECES"))
    assert is_event_contract(
        SimpleNamespace(secType="FOP", exchange="CME", tradingClass="ES"),
        SimpleNamespace(eventContract1="event-id"),
    )
    assert not is_event_contract(SimpleNamespace(secType="FOP", exchange="CME", tradingClass="ES"))
    assert not is_event_contract(SimpleNamespace(secType="OPT", exchange="SMART", tradingClass="AAPL"))


def test_capability_endpoint_requires_read_access():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes.trading import router
    from app.core.config import Settings, get_settings

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, env='test', auth_enabled=True,
                                                               auth_agent_token='read-only-test-token')
    with TestClient(app) as http:
        assert http.get('/trading/contracts/capabilities').status_code == 401
        response = http.get('/trading/contracts/capabilities', headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200 and response.json()['products']


def test_unlisted_security_types_get_only_guarded_generic_fallbacks():
    response = contract_capabilities('newtype')
    assert len(response.products) == 1
    row = response.products[0]
    assert row.sec_type == 'NEWTYPE'
    assert row.discovery == row.generic_quote == row.generic_history == 'conditional'
    assert row.portfolio_read == row.open_orders_read == 'conditional'
    assert row.generic_position_pnl == 'unsupported'
    assert row.risk_preview == 'unsupported'
    assert row.paper_margin_preview == 'experimental_paper_opt_in'
    assert row.paper_order_adapter == row.guarded_paper_execution == 'unsupported'
    assert row.paper_execution == row.live_execution == 'blocked'


def test_futures_continuous_futures_selector_is_discovery_only():
    row = contract_capabilities('FUT+CONTFUT').products[0]
    assert row.discovery == 'conditional'
    assert row.generic_quote == row.generic_history == 'unsupported'
    assert row.paper_execution == row.live_execution == 'blocked'


def test_capability_query_rejects_unbounded_or_non_sec_type_values():
    import pytest

    with pytest.raises(ValueError, match='sec_type'):
        contract_capabilities('X' * 25)
    with pytest.raises(ValueError, match='sec_type'):
        contract_capabilities('BAG;STK')
    with pytest.raises(ValueError, match='sec_type'):
        contract_capabilities('ß')


def test_capability_endpoint_can_describe_unlisted_security_type():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes.trading import router
    from app.core.config import Settings, get_settings

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, env='test', auth_enabled=True, auth_agent_token='read-only-test-token')
    with TestClient(app) as http:
        response = http.get('/trading/contracts/capabilities?sec_type=newtype',
                            headers={'Authorization': 'Bearer read-only-test-token'})
        malformed = http.get('/trading/contracts/capabilities?sec_type=bad%3Bvalue',
                             headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200
    row = response.json()['products'][0]
    assert row['sec_type'] == 'NEWTYPE'
    assert row['paper_execution'] == row['live_execution'] == 'blocked'
    assert malformed.status_code == 422


async def test_mcp_capability_tool_exposes_the_same_bounded_filter():
    from app.mcp_server import mcp

    tools = await mcp.list_tools()
    tool = next(item for item in tools if item.name == 'trading_contract_capabilities')
    schema = tool.inputSchema['properties']['sec_type']['anyOf'][0]
    assert schema['maxLength'] == 24
    assert schema['pattern'] == r'^[A-Za-z+]+$'
