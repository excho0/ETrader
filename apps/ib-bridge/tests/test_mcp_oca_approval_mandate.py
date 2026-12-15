from contextlib import asynccontextmanager
import pytest


@pytest.mark.asyncio
async def test_mcp_oca_submission_remains_blocked_with_approved_pair_mandate(monkeypatch):
    from app import mcp_server
    from app.core.security import EXECUTE_SCOPE
    from app.core.errors import TradingValidationError

    scopes = []
    service_requested = False

    class Service:
        async def submit_position_exit_oca(self, request):
            nonlocal service_requested
            service_requested = True
            raise AssertionError("blocked MCP tool must not call the trading service")

    @asynccontextmanager
    async def context():
        yield Service()

    monkeypatch.setattr(mcp_server, "require_mcp_scopes", lambda scope: scopes.append(scope))
    monkeypatch.setattr(mcp_server, "current_trading_service", context)

    with pytest.raises(TradingValidationError, match="disabled pending connected Paper verification"):
        await mcp_server.submit_position_exit_oca(
            symbol="AAPL",
            quantity=1,
            take_profit_price=120,
            stop_loss_price=90,
            client_request_id="oca-request",
            approval_mandate_id="pair-mandate-secret",
        )
    assert scopes == [EXECUTE_SCOPE]
    assert not service_requested
