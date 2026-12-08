import asyncio
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient


def broker(monkeypatch):
    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.03))
    client.ensure_connected = AsyncMock()
    monkeypatch.setattr(client, 'is_connected', lambda: True)
    monkeypatch.setattr(client.ib.client, 'getReqId', lambda: 101)
    monkeypatch.setattr(client.ib.client, 'reqPnLSingle', lambda *args: None)
    canceled = []
    monkeypatch.setattr(client.ib.client, 'cancelPnLSingle', lambda req_id: canceled.append(req_id))
    return client, canceled


async def test_fresh_callback_is_copied_and_owned_subscription_released(monkeypatch):
    client, canceled = broker(monkeypatch)
    task = asyncio.create_task(client.observe_generic_pnl_single(account='DU123', model_code='', con_id=42))
    await asyncio.sleep(0)
    client.ib.wrapper.pnlSingle(101, 0, -1.0, 2.0, 3.0, 4.0)
    pnl, timestamp = await task
    assert pnl.position == 0 and pnl.dailyPnL == -1 and timestamp is not None
    assert canceled == [101] and not client.ib.pnlSingle('DU123', '', 42)
    assert len(client.ib.pnlSingleEvent) == 0


@pytest.mark.parametrize('cancel', [False, True])
async def test_timeout_and_cancellation_release_only_owned_subscription(monkeypatch, cancel):
    client, canceled = broker(monkeypatch)
    task = asyncio.create_task(client.observe_generic_pnl_single(account='DU123', model_code='', con_id=42))
    await asyncio.sleep(0)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await task == (None, None)
    assert canceled == [101] and not client.ib.pnlSingle('DU123', '', 42)
    assert len(client.ib.pnlSingleEvent) == 0


async def test_existing_subscription_is_not_cancelled_or_treated_as_fresh(monkeypatch):
    client, canceled = broker(monkeypatch)
    cached = client.ib.reqPnLSingle('DU123', '', 42)
    cached.position = 99
    assert await client.observe_generic_pnl_single(account='DU123', model_code='', con_id=42) == (None, None)
    assert canceled == [] and client.ib.pnlSingle('DU123', '', 42)[0] is cached


async def test_reconnect_invalidates_observation(monkeypatch):
    client, _ = broker(monkeypatch)
    task = asyncio.create_task(client.observe_generic_pnl_single(account='DU123', model_code='', con_id=42))
    await asyncio.sleep(0)
    client._session_generation += 1
    client.ib.wrapper.pnlSingle(101, 0, 1, 2, 3, 4)
    with pytest.raises(TradingValidationError, match='session changed'):
        await task


async def test_failed_cleanup_blocks_more_requests_until_reconnect(monkeypatch):
    client, _ = broker(monkeypatch)
    def fail(_): raise RuntimeError('PRIVATE_CLEANUP')
    monkeypatch.setattr(client.ib.client, 'cancelPnLSingle', fail)
    with pytest.raises(TradingValidationError, match='cleanup failed') as error:
        await client.observe_generic_pnl_single(account='DU123', model_code='', con_id=42)
    assert 'PRIVATE_CLEANUP' not in str(error.value)
    with pytest.raises(TradingValidationError, match='requires reconnect'):
        await client.observe_generic_pnl_single(account='DU123', model_code='', con_id=43)


async def test_failed_subscription_request_does_not_leak_exception(monkeypatch):
    import traceback
    client, canceled = broker(monkeypatch)
    def fail(*args): raise RuntimeError('PRIVATE_REQUEST')
    monkeypatch.setattr(client.ib.client, 'reqPnLSingle', fail)
    with pytest.raises(TradingValidationError, match='request failed') as error:
        await client.observe_generic_pnl_single(account='DU123', model_code='', con_id=42)
    assert 'PRIVATE_REQUEST' not in ''.join(traceback.format_exception(error.value))
    assert error.value.__context__ is None and canceled == [101]


def test_generic_pnl_endpoint_requires_read_scope():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings
    from app.models.trading import GenericContractPnLResponse

    async def observe(_):
        return GenericContractPnLResponse(account='DU123', model_code='', con_id=42,
                                          sec_type='FUT', symbol='ES', exchange='CME', contract_currency='USD')
    service = type('Service', (), {'get_generic_contract_pnl': staticmethod(observe)})()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, env='test', auth_enabled=True,
                                                               auth_agent_token='read-only-test-token')
    with TestClient(app) as http:
        assert http.post('/trading/contracts/pnl', json={'con_id': 42, 'exchange': 'CME'}).status_code == 401
        response = http.post('/trading/contracts/pnl', json={'con_id': 42, 'exchange': 'CME'},
                             headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200 and response.json()['value_currency'] is None
