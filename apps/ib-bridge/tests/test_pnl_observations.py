import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ib_async import Contract, IB

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import InstrumentContractSpec
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def broker(monkeypatch):
    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.05))
    client._ib = IB()
    monkeypatch.setattr(client, 'is_connected', lambda: True)
    async def connected(): pass
    monkeypatch.setattr(client, 'ensure_connected', connected)
    async def accounts(): return ['DU123']
    monkeypatch.setattr(client, 'managed_accounts', accounts)
    monkeypatch.setattr(client.ib.client, 'getReqId', lambda: 101)
    monkeypatch.setattr(client.ib.client, 'reqPnLSingle', lambda *args: None)
    monkeypatch.setattr(client.ib.client, 'reqPnL', lambda *args: None)
    monkeypatch.setattr(client.ib.client, 'cancelPnL', lambda *args: None)
    monkeypatch.setattr(client.ib.client, 'cancelPnLSingle', lambda *args: None)
    return client


@pytest.mark.asyncio
async def test_default_and_cached_position_are_unavailable_without_a_new_callback(monkeypatch):
    client = broker(monkeypatch)
    pnl, received = await client.symbol_pnl_single(account='DU123', model_code='', con_id=42)
    assert pnl is None and received is None
    cached = client.ib.reqPnLSingle('DU123', '', 42)
    cached.position = 99
    pnl, received = await client.symbol_pnl_single(account='DU123', model_code='', con_id=42)
    assert pnl is None and received is None
    assert len(client.ib.pnlSingleEvent) == 0


@pytest.mark.asyncio
async def test_real_wrapper_callback_can_establish_zero_position(monkeypatch):
    client = broker(monkeypatch)
    task = asyncio.create_task(client.symbol_pnl_single(account='DU123', model_code='', con_id=42))
    await asyncio.sleep(0)
    target = client.ib.pnlSingle('DU123', '', 42)[0]
    client.ib.wrapper.pnlSingle(101, 0, 1.0, 2.0, 3.0, 4.0)
    pnl, received = await task
    assert pnl.position == 0 and pnl.dailyPnL == 1.0 and received is not None
    target.position = 7
    assert pnl.position == 0


@pytest.mark.asyncio
async def test_cancel_and_reconnect_do_not_return_observation(monkeypatch):
    client = broker(monkeypatch)
    task = asyncio.create_task(client.account_pnl(account='DU123'))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(client.ib.pnlEvent) == 0
    task = asyncio.create_task(client.account_pnl(account='DU123'))
    await asyncio.sleep(0)
    client._session_generation += 1
    client.ib.wrapper.pnl(101, 1.0, 2.0, 3.0)
    with pytest.raises(TradingValidationError, match='session changed'):
        await task


@pytest.mark.asyncio
async def test_service_does_not_invent_position_and_validates_account():
    service = TradingService(Settings(env='test'))
    async def accounts(): return ['DU123']
    async def qualify(_): return Contract(conId=42, symbol='ABC', exchange='SMART', currency='USD')
    async def no_data(**kwargs): return None, None
    client = SimpleNamespace(managed_accounts=accounts, qualify_contract=qualify, symbol_pnl_single=no_data,
                             is_connected=lambda: True, _session_generation=1)
    service._client = client
    response = await service.get_symbol_pnl(InstrumentContractSpec(symbol='ABC'))
    assert response.position is None and response.observed_at is None and 'No fresh' in response.notice
    with pytest.raises(TradingValidationError, match='managed broker account'):
        await service.get_symbol_pnl(InstrumentContractSpec(symbol='ABC'), account='DU999')
    async def wrong(**kwargs):
        return SimpleNamespace(account='DU123', modelCode='', conId=99), datetime.now(UTC)
    client.symbol_pnl_single = wrong
    with pytest.raises(TradingValidationError, match='identity'):
        await service.get_symbol_pnl(InstrumentContractSpec(symbol='ABC'))


@pytest.mark.asyncio
async def test_empty_model_does_not_reuse_another_model_subscription(monkeypatch):
    client = broker(monkeypatch)
    ids = iter([101, 102])
    monkeypatch.setattr(client.ib.client, 'getReqId', lambda: next(ids))
    client.ib.reqPnL('DU123', 'MODEL_A')
    task = asyncio.create_task(client.account_pnl(account='DU123', model_code=''))
    await asyncio.sleep(0)
    client.ib.wrapper.pnl(101, 10, 10, 10)
    assert not task.done()
    client.ib.wrapper.pnl(102, 1, 2, 3)
    result, received = await task
    assert result.modelCode == '' and result.dailyPnL == 1 and received is not None


@pytest.mark.asyncio
async def test_subscription_limit_allows_reuse_but_blocks_new_subscription(monkeypatch):
    client = broker(monkeypatch)
    client._settings.pnl_max_active_subscriptions = 1
    client.ib.reqPnL('DU123', '')
    with pytest.raises(TradingValidationError, match='limit reached'):
        await client.symbol_pnl_single(account='DU123', model_code='', con_id=42)
    result, timestamp = await client.account_pnl(account='DU123')
    assert result is None and timestamp is None


@pytest.mark.asyncio
async def test_cancel_subscription_matches_exact_model_and_is_idempotent(monkeypatch):
    client = broker(monkeypatch)
    ids = iter([101, 102])
    monkeypatch.setattr(client.ib.client, 'getReqId', lambda: next(ids))
    cancelled = []
    monkeypatch.setattr(client.ib.client, 'cancelPnL', lambda req_id: cancelled.append(req_id))
    client.ib.reqPnL('DU123', 'MODEL_A')
    client.ib.reqPnL('DU123', '')
    assert await client.cancel_pnl_subscription(account='DU123', model_code='', con_id=None, expected_generation=0, expected_accounts=['DU123'])
    assert cancelled == [102] and client.ib.pnl('DU123')[0].modelCode == 'MODEL_A'
    assert not await client.cancel_pnl_subscription(account='DU123', model_code='', con_id=None, expected_generation=0, expected_accounts=['DU123'])
    assert cancelled == [102]


@pytest.mark.asyncio
async def test_cancel_single_subscription_preserves_other_contracts(monkeypatch):
    client = broker(monkeypatch)
    ids = iter([101, 102])
    monkeypatch.setattr(client.ib.client, 'getReqId', lambda: next(ids))
    cancelled = []
    monkeypatch.setattr(client.ib.client, 'cancelPnLSingle', lambda req_id: cancelled.append(req_id))
    client.ib.reqPnLSingle('DU123', '', 42)
    client.ib.reqPnLSingle('DU123', '', 43)
    assert await client.cancel_pnl_subscription(account='DU123', model_code='', con_id=42, expected_generation=0, expected_accounts=['DU123'])
    assert cancelled == [101] and [p.conId for p in client.ib.pnlSingle('DU123')] == [43]


@pytest.mark.asyncio
async def test_cancel_rejects_foreign_account_before_touching_subscription():
    from app.models.trading import CancelPnLSubscriptionRequest
    service = TradingService(Settings(env='test'))
    async def accounts(): return ['DU123']
    async def cancel(**kwargs): raise AssertionError('must not cancel')
    service._client = SimpleNamespace(managed_accounts=accounts, cancel_pnl_subscription=cancel,
                                      _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingValidationError, match='managed broker account'):
        await service.cancel_pnl_subscription(CancelPnLSubscriptionRequest(account='DU999'))


@pytest.mark.asyncio
async def test_account_pnl_rejects_mutated_managed_accounts():
    service = TradingService(Settings(env='test'))
    accounts = ['DU1']
    calls = 0
    async def managed():
        nonlocal calls
        calls += 1
        if calls == 2:
            accounts.append('DU2')
        return accounts
    async def observe(**kwargs): return None, None
    service._client = SimpleNamespace(managed_accounts=managed, account_pnl=observe,
                                      _session_generation=1, is_connected=lambda: True)
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_account_pnl()
