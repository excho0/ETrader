from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


@pytest.mark.asyncio
async def test_policy_distinguishes_configuration_from_current_binding_and_live_block():
    settings = Settings(env='test', ib_target_mode='paper', ib_paper_account='DU_TEST',
                        ib_read_only=False, allow_paper_orders=True, allow_live_orders=True,
                        risk_allow_orders_without_quote=True)
    service = TradingService(settings)
    client = IBGatewayClient(settings)
    client._connected_mode = 'paper'
    client._ib = SimpleNamespace(isConnected=lambda: True, managedAccounts=lambda: ['DU_TEST'])
    service._client = client
    result = await service.get_policy_profile()
    assert result.daily_exposure_accounting_available is False
    assert "not cumulative daily exposure" in result.daily_exposure_notice
    assert result.risk_allow_orders_without_quote is True
    assert result.paper_order_submission_configured and result.live_order_submission_configured
    assert not result.paper_order_submission_enabled and not result.live_order_submission_enabled
    assert 'account-value and FX verification' in result.submission_status_notice
    client._ib = SimpleNamespace(isConnected=lambda: False, managedAccounts=lambda: ['DU_TEST'])
    assert not (await service.get_policy_profile()).paper_order_submission_enabled
    client._ib = SimpleNamespace(isConnected=lambda: True, managedAccounts=lambda: ['DU_OTHER'])
    assert not (await service.get_policy_profile()).paper_order_submission_enabled
    client._ib = SimpleNamespace(isConnected=lambda: True, managedAccounts=lambda: ['DU_TEST'])
    settings.ib_read_only = True
    assert not (await service.get_policy_profile()).paper_order_submission_enabled


@pytest.mark.asyncio
async def test_account_risk_reports_binding_not_only_configuration():
    settings = Settings(env='test', allow_paper_orders=True, ib_read_only=True)
    service = TradingService(settings)
    async def accounts(): return ['DU_TEST']
    async def empty(): return []
    async def observe(*, account): return [], datetime.now(UTC)
    client = SimpleNamespace(managed_accounts=accounts, account_summary=empty, observe_account_summary=observe, positions=empty,
                             open_trades=empty, _session_generation=1, connected_mode='paper',
                             is_connected=lambda: True)
    service._client = client
    result = await service.get_account_risk_snapshot()
    assert result.paper_order_submission_configured and not result.paper_order_submission_enabled
