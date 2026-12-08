from types import SimpleNamespace

import pytest
from ib_async import Contract, PortfolioItem, Position

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def make_service(portfolio, positions):
    async def managed(): return ['DU1']
    async def portfolio_rows(): return portfolio
    async def position_rows(): return positions
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(managed_accounts=managed, portfolio=portfolio_rows, positions=position_rows,
                                      _session_generation=1, is_connected=lambda: True)
    return service


@pytest.mark.asyncio
async def test_portfolio_preserves_contract_type_and_does_not_claim_reconciliation():
    contract = Contract(secType='OPT', conId=123, symbol='ABC', currency='USD', exchange='SMART', multiplier='100')
    portfolio = [PortfolioItem(contract, 2, 3, 600, 2, 1, 0, 'DU1')]
    positions = [Position('DU1', contract, 2, 2)]
    result = await make_service(portfolio, positions).get_generic_portfolio()
    assert result.items[0].sec_type == 'OPT' and result.items[0].multiplier == '100'
    assert not result.reconciliation_complete and result.warnings
    positions.clear()
    result = await make_service(portfolio, positions).get_generic_portfolio()
    assert any('does not match' in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_portfolio_rejects_unattributed_rows():
    contract = Contract(secType='STK', conId=123, symbol='ABC')
    positions = [Position(' ', contract, 2, 2)]
    with pytest.raises(TradingValidationError, match='account identity'):
        await make_service([], positions).get_generic_portfolio()


@pytest.mark.asyncio
async def test_portfolio_rejects_session_change():
    service = make_service([], [])
    async def positions():
        service._client._session_generation += 1
        return []
    service._client.positions = positions
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_generic_portfolio()
