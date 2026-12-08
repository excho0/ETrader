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


@pytest.mark.asyncio
@pytest.mark.parametrize('sec_type', ['STK', 'OPT', 'FUT', 'FOP', 'BOND', 'CRYPTO', 'EVENT', 'BAG', 'UNKNOWN', ''])
async def test_portfolio_preserves_broker_type_without_assuming_support(sec_type):
    contract = Contract(secType=sec_type, conId=123, symbol='XYZ', currency='USD', exchange='SMART')
    portfolio = [PortfolioItem(contract, 1, 2, 2, 1, 0, 0, 'DU1')]
    positions = [Position('DU1', contract, 1, 1)]
    result = await make_service(portfolio, positions).get_generic_portfolio()
    assert result.items[0].sec_type == sec_type
    assert result.reconciliation_complete is False


@pytest.mark.asyncio
async def test_multiple_accounts_require_explicit_selection_and_recheck_identity():
    service = make_service([], [])
    async def multiple(): return ['DU1', 'DU2']
    service._client.managed_accounts = multiple
    with pytest.raises(TradingValidationError, match='Select an account'):
        await service.get_generic_portfolio()
    assert (await service.get_generic_portfolio('DU2')).account == 'DU2'
    with pytest.raises(TradingValidationError, match='not available'):
        await service.get_generic_portfolio('DU3')
    calls = 0
    async def changed():
        nonlocal calls
        calls += 1
        return ['DU1'] if calls == 1 else ['DU2']
    service._client.managed_accounts = changed
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_generic_portfolio()


def test_rest_portfolio_requires_read_token_and_preserves_account_filter():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings

    service = make_service([], [])
    settings = Settings(_env_file=None, env='test', auth_enabled=True, auth_agent_token='read-only-test-token')
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(app) as client:
        assert client.get('/trading/contracts/portfolio').status_code == 401
        response = client.get('/trading/contracts/portfolio?account=DU1', headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200
    assert response.json()['account'] == 'DU1'
    assert response.json()['reconciliation_complete'] is False
