from types import SimpleNamespace

import pytest
from ib_async import Contract, PortfolioItem, Position

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


@pytest.mark.asyncio
async def test_portfolio_preserves_derivative_and_reports_mismatch():
    service = TradingService(Settings(env="test"))
    contract = Contract(secType="OPT", conId=123, symbol="SPY", currency="USD", exchange="SMART",
                        lastTradeDateOrContractMonth="20271217", multiplier="100", strike=500, right="C")
    item = PortfolioItem(contract=contract, position=2, marketPrice=5, marketValue=1000,
                         averageCost=400, unrealizedPNL=200, realizedPNL=0, account="DU1")
    position = Position(account="DU1", contract=contract, position=2, avgCost=400)
    async def accounts(): return ["DU1"]
    async def portfolio(): return [item]
    async def positions(): return [position]
    service._client = SimpleNamespace(managed_accounts=accounts, broker_portfolio=portfolio, positions=positions,
                                      _session_generation=1, is_connected=lambda: True)
    result = await service.get_generic_portfolio()
    assert not result.reconciliation_complete
    assert "cannot establish a complete broker reconciliation" in result.notice
    assert result.items[0].sec_type == "OPT" and result.items[0].multiplier == "100"
    assert result.items[0].market_value == 1000

    async def no_positions(): return []
    service._client.positions = no_positions
    mismatch = await service.get_generic_portfolio()
    assert not mismatch.reconciliation_complete and mismatch.warnings

    async def no_portfolio(): return []
    service._client.broker_portfolio = no_portfolio
    empty = await service.get_generic_portfolio()
    assert not empty.reconciliation_complete
    assert any("synchronization" in warning for warning in empty.warnings)


@pytest.mark.asyncio
async def test_portfolio_requires_explicit_account_when_ambiguous():
    service = TradingService(Settings(env="test"))
    async def accounts(): return ["DU1", "DU2"]
    service._client = SimpleNamespace(managed_accounts=accounts)
    with pytest.raises(TradingValidationError, match="Select an account"):
        await service.get_generic_portfolio()
    with pytest.raises(TradingValidationError, match="not available"):
        await service.get_generic_portfolio("DU3")
