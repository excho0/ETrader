from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['get_recent_executions', 'get_order_status'])
async def test_observations_detect_mutation_of_shared_account_list(method):
    accounts = ['DU1']
    calls = 0

    async def managed():
        nonlocal calls
        calls += 1
        if calls == 2:
            accounts.append('DU2')
        return accounts

    async def empty():
        return []

    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(managed_accounts=managed, fills=empty, open_trades=empty,
                                      _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingValidationError, match='session changed'):
        if method == 'get_order_status':
            await service.get_order_status('10')
        else:
            await service.get_recent_executions()
