from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.models.trading import (
    ApprovalMandateRequest, CancelPnLSubscriptionRequest, ContractComboLeg,
    ContractDiscoveryRequest, ContractVenueMarketRuleRequest, DeltaNeutralFields,
    GenericContractPnLRequest, GenericContractQuoteRequest, OptionChainRequest,
    PaperMarginPreviewRequest,
)


CASES = [
    (ContractComboLeg, 'con_id', {'ratio': 1, 'action': 'BUY', 'exchange': 'SMART'}),
    (DeltaNeutralFields, 'con_id', {'delta': 0.2, 'price': 1}),
    (ContractDiscoveryRequest, 'con_id', {}),
    (ContractVenueMarketRuleRequest, 'con_id', {'exchange': 'SMART'}),
    (GenericContractQuoteRequest, 'con_id', {'exchange': 'SMART'}),
    (OptionChainRequest, 'underlying_con_id', {'underlying_exchange': 'SMART'}),
    (PaperMarginPreviewRequest, 'con_id', {'account': 'DU123', 'exchange': 'SMART', 'action': 'BUY',
                                          'quantity': 1.0, 'limit_price': 10.0}),
    (GenericContractPnLRequest, 'con_id', {'exchange': 'SMART'}),
    (CancelPnLSubscriptionRequest, 'con_id', {'account': 'DU123'}),
]


@pytest.mark.parametrize('model,field,base', CASES)
@pytest.mark.parametrize('bad', [True, False, 1.0, '1', -1, 2147483647, 10**100])
def test_contract_identifiers_reject_ambiguous_or_out_of_range_values(model, field, base, bad):
    with pytest.raises(ValidationError):
        model(**(base | {field: bad}))


@pytest.mark.parametrize('model,field,base', CASES)
@pytest.mark.parametrize('valid', [1, 2147483646])
def test_positive_boundary_identifiers_preserved(model, field, base, valid):
    result = model(**(base | {field: valid}))
    assert getattr(result, field) == valid


def test_discovery_zero_is_only_allowed_as_an_implicit_identity_sentinel():
    result = ContractDiscoveryRequest(con_id=0, sec_type='STK', symbol='AAPL')
    assert result.con_id == 0
    with pytest.raises(ValidationError):
        ContractDiscoveryRequest(con_id=0)


@pytest.mark.parametrize('bad', [True, 1.0, '1', 0, 2147483647])
def test_approval_contract_ids_are_also_strict_and_bounded(bad):
    with pytest.raises(ValidationError):
        ApprovalMandateRequest(contract_ids=[bad], max_order_notional=10)


def test_market_session_http_rejects_noninteger_query_before_service():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import Settings, get_settings
    from app.models.trading import MarketSessionStatusResponse

    observed = []
    async def get_status(*, con_id, exchange):
        observed.append(con_id)
        return MarketSessionStatusResponse(market='TEST', timezone=None, current_time='2026-01-01T00:00:00Z',
                                           session='unknown', is_open=None)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: SimpleNamespace(get_market_session_status=get_status)
    app.dependency_overrides[get_settings] = lambda: Settings(env='test', auth_enabled=True,
        auth_agent_token='agent-test-token', auth_execute_token='execution-test-token')
    headers = {'Authorization': 'Bearer agent-test-token'}
    with TestClient(app) as http:
        for value in ['true', '1.0', '1e0', '2147483647']:
            result = http.get('/trading/market-session', params={'con_id': value, 'exchange': 'SMART'}, headers=headers)
            assert result.status_code == 422, (value, result.text)
        result = http.get('/trading/market-session', params={'con_id': '123', 'exchange': 'SMART'}, headers=headers)
        assert result.status_code == 200
    assert observed == [123]


@pytest.mark.asyncio
async def test_market_session_mcp_enforces_identifier_before_service(monkeypatch):
    from app import mcp_server
    from app.models.trading import MarketSessionStatusResponse
    from mcp.server.fastmcp.exceptions import ToolError
    seen = []
    async def get_status(*, con_id, exchange):
        seen.append(con_id)
        return MarketSessionStatusResponse(market='TEST', timezone=None, current_time='2026-01-01T00:00:00Z',
                                           session='unknown', is_open=None)
    @asynccontextmanager
    async def context():
        yield SimpleNamespace(get_market_session_status=get_status)
    monkeypatch.setattr(mcp_server, 'require_mcp_scopes', lambda *_: None)
    monkeypatch.setattr(mcp_server, 'current_trading_service', context)
    for bad in [True, 1.0, '123', 2147483647]:
        with pytest.raises(ToolError, match='validation error'):
            await mcp_server.mcp.call_tool('trading_market_session_status', {'con_id': bad, 'exchange': 'SMART'})
    assert seen == []
    await mcp_server.mcp.call_tool('trading_market_session_status', {'con_id': 123, 'exchange': 'SMART'})
    assert seen == [123]


@pytest.mark.asyncio
async def test_approval_mcp_rejects_ambiguous_ids_before_creating_mandate(monkeypatch):
    from app import mcp_server
    from mcp.server.fastmcp.exceptions import ToolError
    seen = []
    @asynccontextmanager
    async def context():
        seen.append('service')
        yield SimpleNamespace()
    monkeypatch.setattr(mcp_server, 'require_mcp_scopes', lambda *_: None)
    monkeypatch.setattr(mcp_server, 'current_trading_service', context)
    for bad in [True, 1.0, '1', 2147483647]:
        with pytest.raises(ToolError, match='validation error'):
            await mcp_server.mcp.call_tool('trading_create_approval_mandate',
                                           {'max_order_notional': 10.0, 'contract_ids': [bad]})
    assert seen == []


@pytest.mark.parametrize('model,field,base', [case for case in CASES if case[0] is not ContractDiscoveryRequest])
def test_zero_is_rejected_for_non_discovery_requests(model, field, base):
    with pytest.raises(ValidationError):
        model(**(base | {field: 0}))
