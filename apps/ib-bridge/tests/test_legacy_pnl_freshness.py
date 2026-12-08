import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ib_async import Contract

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import InstrumentContractSpec
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def broker(monkeypatch):
    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.03))
    client.ensure_connected = AsyncMock()
    monkeypatch.setattr(client, 'is_connected', lambda: True)
    ids = iter([101, 102, 103])
    monkeypatch.setattr(client.ib.client, 'getReqId', lambda: next(ids))
    monkeypatch.setattr(client.ib.client, 'reqPnL', lambda *args: None)
    canceled = []
    monkeypatch.setattr(client.ib.client, 'cancelPnL', lambda req_id: canceled.append(req_id))
    return client, canceled


async def test_account_pnl_waits_for_new_exact_model_and_cleans_up(monkeypatch):
    client, canceled = broker(monkeypatch)
    other = client.ib.reqPnL('DU123', 'MODEL_A')
    task = asyncio.create_task(client.account_pnl(account='DU123'))
    await asyncio.sleep(0)
    client.ib.wrapper.pnl(101, 10, 20, 30)
    assert not task.done()
    client.ib.wrapper.pnl(102, 0, -2, 3)
    observed, received = await task
    assert observed.dailyPnL == 0 and observed.unrealizedPnL == -2 and received is not None
    assert canceled == [102] and client.ib.pnl('DU123')[0] is other


async def test_account_timeout_and_cancellation_do_not_return_cached_values(monkeypatch):
    client, canceled = broker(monkeypatch)
    cached = client.ib.reqPnL('DU123', '')
    cached.dailyPnL = 42
    assert await client.account_pnl(account='DU123') == (None, None)
    task = asyncio.create_task(client.account_pnl(account='DU123'))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.ib.pnl('DU123')[0] is cached and not canceled


async def test_service_reports_unknown_position_without_new_callback():
    service = TradingService(Settings(env='test'))
    async def accounts(): return ['DU123']
    async def qualify(_): return Contract(conId=42, symbol='ABC', exchange='SMART', currency='USD')
    async def no_data(**kwargs): return None, None
    service._client = SimpleNamespace(managed_accounts=accounts, qualify_contract=qualify,
        symbol_pnl_single=no_data, is_connected=lambda: True, _session_generation=1)
    result = await service.get_symbol_pnl(InstrumentContractSpec(symbol='ABC'))
    assert result.position is None and result.observed_at is None and 'No fresh' in result.notice
    with pytest.raises(TradingValidationError, match='managed broker account'):
        await service.get_symbol_pnl(InstrumentContractSpec(symbol='ABC'), account='DU999')


async def test_account_change_during_callback_fails_closed():
    service = TradingService(Settings(env='test'))
    calls = 0
    async def accounts():
        nonlocal calls
        calls += 1
        return ['DU123'] if calls == 1 else ['DU123', 'DU456']
    async def observe(**kwargs): return None, None
    service._client = SimpleNamespace(managed_accounts=accounts, account_pnl=observe,
                                     is_connected=lambda: True, _session_generation=1)
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_account_pnl()
