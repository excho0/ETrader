from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import CancelPnLSubscriptionRequest
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def broker(monkeypatch):
    client = IBGatewayClient(Settings(env='test', pnl_max_active_subscriptions=2))
    client.ensure_connected = AsyncMock()
    client.managed_accounts = AsyncMock(return_value=['DU1'])
    monkeypatch.setattr(client, 'is_connected', lambda: True)
    ids = iter([101, 102, 103])
    monkeypatch.setattr(client.ib.client, 'getReqId', lambda: next(ids))
    monkeypatch.setattr(client.ib.client, 'reqPnL', lambda *args: None)
    monkeypatch.setattr(client.ib.client, 'reqPnLSingle', lambda *args: None)
    canceled = []
    monkeypatch.setattr(client.ib.client, 'cancelPnL', lambda req_id: canceled.append(req_id))
    monkeypatch.setattr(client.ib.client, 'cancelPnLSingle', lambda req_id: canceled.append(req_id))
    return client, canceled


async def test_account_pnl_rejects_reconnect_during_initial_account_read():
    account_pnl = AsyncMock()
    service = TradingService(Settings(env='test'))
    client = SimpleNamespace(ensure_connected=AsyncMock(), is_connected=lambda: True,
                             _session_generation=1, account_pnl=account_pnl)
    async def accounts():
        client._session_generation += 1
        return ['DU1']
    client.managed_accounts = accounts
    service._client = client
    with pytest.raises(TradingValidationError, match='changed during managed-account verification'):
        await service.get_account_pnl()
    account_pnl.assert_not_awaited()

async def test_release_exact_default_model_and_leave_other_model(monkeypatch):
    client, canceled = broker(monkeypatch)
    client.ib.reqPnL('DU1', 'OTHER')
    client.ib.reqPnL('DU1', '')
    assert await client.cancel_pnl_subscription(account='DU1', model_code='', con_id=None, expected_generation=0, expected_accounts=['DU1'])
    assert canceled == [102] and client.ib.pnl('DU1')[0].modelCode == 'OTHER'
    assert not await client.cancel_pnl_subscription(account='DU1', model_code='', con_id=None, expected_generation=0, expected_accounts=['DU1'])


async def test_release_exact_contract_and_reject_changed_session(monkeypatch):
    client, canceled = broker(monkeypatch)
    client.ib.reqPnLSingle('DU1', '', 42)
    client.ib.reqPnLSingle('DU1', '', 43)
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.cancel_pnl_subscription(account='DU1', model_code='', con_id=42, expected_generation=9, expected_accounts=['DU1'])
    assert not canceled
    assert await client.cancel_pnl_subscription(account='DU1', model_code='', con_id=42, expected_generation=0, expected_accounts=['DU1'])
    assert canceled == [101] and client.ib.pnlSingle('DU1', '', 43)


async def test_limit_blocks_new_subscription_but_does_not_cancel_existing(monkeypatch):
    client, canceled = broker(monkeypatch)
    client.ib.reqPnL('DU1', 'A')
    client.ib.reqPnL('DU1', 'B')
    with pytest.raises(TradingValidationError, match='limit'):
        await client.account_pnl(account='DU1', model_code='C')
    assert canceled == [] and len(client.ib.pnl()) == 2


async def test_service_rejects_foreign_account_and_rechecks_before_release():
    svc = TradingService(Settings(env='test'))
    calls = 0
    async def accounts():
        nonlocal calls
        calls += 1
        return ['DU1'] if calls == 1 else ['DU1', 'DU2']
    cancel = AsyncMock()
    svc._client = SimpleNamespace(managed_accounts=accounts, cancel_pnl_subscription=cancel,
                                  is_connected=lambda: True, _session_generation=1)
    with pytest.raises(TradingValidationError, match='session changed'):
        await svc.cancel_pnl_subscription(CancelPnLSubscriptionRequest(account='DU1'))
    cancel.assert_not_awaited()
    calls = 0
    with pytest.raises(TradingValidationError, match='managed broker account'):
        await svc.cancel_pnl_subscription(CancelPnLSubscriptionRequest(account='DU3'))
    cancel.assert_not_awaited()


async def test_cancellation_failure_is_redacted_and_poisoned(monkeypatch):
    client, _ = broker(monkeypatch)
    client.ib.reqPnL('DU1', '')
    def fail(_): raise RuntimeError('PRIVATE_CANCEL')
    monkeypatch.setattr(client.ib.client, 'cancelPnL', fail)
    with pytest.raises(TradingValidationError, match='cancellation failed') as error:
        await client.cancel_pnl_subscription(account='DU1', model_code='', con_id=None, expected_generation=0, expected_accounts=['DU1'])
    assert error.value.__context__ is None and 'PRIVATE_CANCEL' not in str(error.value)
    with pytest.raises(TradingValidationError, match='requires reconnect'):
        await client.account_pnl(account='DU1')


def test_rest_release_requires_authorization():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings
    from app.models.trading import CancelPnLSubscriptionResponse
    async def release(_): return CancelPnLSubscriptionResponse(cancellation_requested=False)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: SimpleNamespace(cancel_pnl_subscription=release)
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, env='test', auth_enabled=True,
                                                               auth_agent_token='read-only-test-token')
    with TestClient(app) as http:
        assert http.post('/trading/pnl/subscriptions/cancel', json={'account': 'DU1'}).status_code == 401
        response = http.post('/trading/pnl/subscriptions/cancel', json={'account': 'DU1'},
                             headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200 and response.json()['cancellation_requested'] is False


async def test_changed_accounts_inside_lock_prevent_release(monkeypatch):
    client, canceled = broker(monkeypatch)
    client.ib.reqPnL('DU1', '')
    client.managed_accounts = AsyncMock(return_value=['DU2'])
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.cancel_pnl_subscription(account='DU1', model_code='', con_id=None,
                                             expected_generation=0, expected_accounts=['DU1'])
    assert not canceled and client.ib.pnl('DU1')


async def test_inconsistent_subscription_mapping_fails_without_cancel(monkeypatch):
    client, canceled = broker(monkeypatch)
    client.ib.reqPnL('DU1', '')
    client.ib.wrapper.pnlKey2ReqId.pop(('DU1', ''))
    with pytest.raises(TradingValidationError, match='identity changed'):
        await client.cancel_pnl_subscription(account='DU1', model_code='', con_id=None,
                                             expected_generation=0, expected_accounts=['DU1'])
    assert not canceled
