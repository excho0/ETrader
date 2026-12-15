from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_mcp_oca_submission_passes_pair_mandate_without_serializing_it(monkeypatch):
    from app import mcp_server
    from app.core.security import EXECUTE_SCOPE

    scopes = []
    captured = {}
    response = SimpleNamespace(status="blocked")

    class Service:
        async def submit_position_exit_oca(self, request):
            captured["request"] = request
            return response

    @asynccontextmanager
    async def context():
        yield Service()

    monkeypatch.setattr(mcp_server, "require_mcp_scopes", lambda scope: scopes.append(scope))
    monkeypatch.setattr(mcp_server, "current_trading_service", context)

    result = await mcp_server.submit_position_exit_oca(
        symbol="AAPL",
        quantity=1,
        take_profit_price=120,
        stop_loss_price=90,
        client_request_id="oca-request",
        approval_mandate_id="pair-mandate-secret",
    )

    request = captured["request"]
    assert scopes == [EXECUTE_SCOPE]
    assert result is response
    assert request.approval_mandate_id == "pair-mandate-secret"
    assert "approval_mandate_id" not in request.model_dump()
    assert "pair-mandate-secret" not in request.model_dump_json()
