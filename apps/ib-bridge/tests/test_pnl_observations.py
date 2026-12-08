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
    monkeypatch.setattr(client.ib.client, 'getReqId', lambda: 101)
    monkeypatch.setattr(client.ib.client, 'reqPnLSingle', lambda *args: None)
    monkeypatch.setattr(client.ib.client, 'reqPnL', lambda *args: None)
    return client


@pytest.mark.asyncio
async def test_default_and_cached_position_are_unavailable_without_a_new_callback(monkeypatch):
    client = broker(monkeypatch)
    pnl, received = await client.symbol_pnl_single(account='DU123', model_code='', con_id=42)
    assert pnl is None and received is None
    cached = client.ib.pnlSingle('DU123', '', 42)[0]
    cached.position = 99
    pnl, received = await client.symbol_pnl_single(account='DU123', model_code='', con_id=42)
    assert pnl is None and received is None
    assert len(client.ib.pnlSingleEvent) == 0


@pytest.mark.asyncio
async def test_real_wrapper_callback_can_establish_zero_position(monkeypatch):
    client = broker(monkeypatch)
    task = asyncio.create_task(client.symbol_pnl_single(account='DU123', model_code='', con_id=42))
    await asyncio.sleep(0)
    client.ib.wrapper.pnlSingle(101, 0, 1.0, 2.0, 3.0, 4.0)
    pnl, received = await task
    assert pnl.position == 0 and pnl.dailyPnL == 1.0 and received is not None
    client.ib.pnlSingle('DU123', '', 42)[0].position = 7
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
