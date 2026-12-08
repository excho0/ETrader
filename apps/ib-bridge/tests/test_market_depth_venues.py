import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def venue(exchange='NYSE', sec_type='STK'):
    return SimpleNamespace(exchange=exchange, secType=sec_type, listingExch='',
                           serviceDataType='Deep2', aggGroup=1)


async def test_venue_catalog_preserves_fields_and_bounds_response():
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(ensure_connected=AsyncMock(), is_connected=lambda: True,
                                      _session_generation=1, market_depth_venues=AsyncMock(return_value=[venue(), venue('CME', 'FUT')]))
    result = await service.get_market_depth_venues(1)
    assert result.total_returned_by_broker == 2 and result.truncated
    assert result.venues[0].exchange == 'NYSE' and result.venues[0].sec_type == 'STK'
    assert 'does not establish' in result.notice
    with pytest.raises(TradingValidationError, match='limit'):
        await service.get_market_depth_venues(501)


@pytest.mark.parametrize('cancel', [False, True])
async def test_uncorrelated_request_poisoned_after_timeout_or_cancellation(cancel):
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.05))
    client.ensure_connected = AsyncMock()
    client.is_connected = lambda: True
    started = asyncio.Event()
    calls = 0
    async def request():
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.Future()
    client._ib.reqMktDepthExchangesAsync = request
    task = asyncio.create_task(client.market_depth_venues())
    await started.wait()
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(TradingValidationError, match='reconnect'):
            await task
    with pytest.raises(TradingValidationError, match='until reconnect'):
        await client.market_depth_venues()
    assert calls == 1
    client._session_generation += 1
    client._ib.reqMktDepthExchangesAsync = AsyncMock(return_value=[venue()])
    assert len(await client.market_depth_venues()) == 1


async def test_session_change_during_venue_request_is_rejected():
    client = IBGatewayClient(Settings(env='test'))
    client.ensure_connected = AsyncMock()
    client.is_connected = lambda: True
    async def request():
        client._session_generation += 1
        return [venue()]
    client._ib.reqMktDepthExchangesAsync = request
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.market_depth_venues()


async def test_venue_requests_are_serialized():
    client = IBGatewayClient(Settings(env='test'))
    client.ensure_connected = AsyncMock()
    client.is_connected = lambda: True
    first_started, release = asyncio.Event(), asyncio.Event()
    calls = 0
    async def request():
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            await release.wait()
        return [venue()]
    client._ib.reqMktDepthExchangesAsync = request
    first = asyncio.create_task(client.market_depth_venues())
    await first_started.wait()
    second = asyncio.create_task(client.market_depth_venues())
    await asyncio.sleep(0)
    assert calls == 1
    release.set()
    assert len(await first) == len(await second) == 1
    assert calls == 2
