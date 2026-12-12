import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService
from ib_async._requests import SingletonKey


def venue(exchange='NYSE', sec_type='STK'):
    return SimpleNamespace(exchange=exchange, secType=sec_type, listingExch='',
                           serviceDataType='Deep2', aggGroup=1)


def depth_frame(decoder, *, exchange='NYSE', sec_type='STK', listing='', data_type='Deep2', agg_group=1):
    proto = decoder._protoDispatch[80].protoClass()
    row = proto.depthMarketDataDescriptions.add()
    row.exchange, row.secType = exchange, sec_type
    row.listingExch, row.serviceDataType, row.aggGroup = listing, data_type, agg_group
    decoder.processProtoBuf(80, proto.SerializeToString())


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


async def test_market_depth_decoder_accepts_a_valid_bounded_frame(monkeypatch):
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.2))
    client.ensure_connected = AsyncMock()
    client.is_connected = lambda: True
    decoder = client.ib.client.decoder
    monkeypatch.setattr(client.ib.client, 'reqMktDepthExchanges',
                        lambda: depth_frame(decoder))
    rows = await client.market_depth_venues()
    assert len(rows) == 1
    assert rows[0].exchange == 'NYSE' and rows[0].secType == 'STK'


async def test_malformed_market_depth_frame_fails_closed_without_raw_log(monkeypatch, caplog):
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.02))
    client.ensure_connected = AsyncMock()
    client.is_connected = lambda: True
    decoder = client.ib.client.decoder
    monkeypatch.setattr(client.ib.client, 'reqMktDepthExchanges',
                        lambda: depth_frame(decoder, data_type='SECRET_CANARY' + 'x' * 256))
    with pytest.raises(TradingValidationError, match='reconnect'):
        await client.market_depth_venues()
    assert 'SECRET_CANARY' not in caplog.text
    with pytest.raises(TradingValidationError, match='until reconnect'):
        await client.market_depth_venues()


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


async def test_foreign_venue_request_is_not_overwritten():
    client = IBGatewayClient(Settings(env='test'))
    client.ensure_connected = AsyncMock()
    occupied = object()
    key = SingletonKey('mktDepthExchanges')
    request = client.ib.wrapper.requests.open(key, container=occupied)
    client.ib.reqMktDepthExchangesAsync = AsyncMock()
    with pytest.raises(TradingValidationError, match='already in progress'):
        await client.market_depth_venues()
    assert client.ib.wrapper.requests.get(key).container is occupied
    client.ib.reqMktDepthExchangesAsync.assert_not_called()
    request.future.cancel()


async def test_broker_exception_is_not_exposed_in_traceback():
    import traceback
    client = IBGatewayClient(Settings(env='test'))
    client.ensure_connected = AsyncMock()
    async def fail(): raise ValueError('PRIVATE_VENUE_CANARY')
    client.ib.reqMktDepthExchangesAsync = fail
    with pytest.raises(TradingValidationError) as error:
        await client.market_depth_venues()
    assert 'PRIVATE_VENUE_CANARY' not in ''.join(traceback.format_exception(error.value))
    assert error.value.__context__ is None


@pytest.mark.parametrize('timeout', [0, -1, float('inf'), float('nan'), 301, True, '30'])
async def test_invalid_timeout_is_rejected_before_connection(timeout):
    client = IBGatewayClient(Settings(env='test').model_copy(update={'ib_request_timeout_seconds': timeout}))
    client.ensure_connected = AsyncMock()
    with pytest.raises(TradingValidationError, match='finite timeout'):
        await client.market_depth_venues()
    client.ensure_connected.assert_not_awaited()


def test_venue_api_requires_read_access():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings

    service = TradingService(Settings(env='test'))
    service._client.market_depth_venues = AsyncMock(return_value=[venue()])
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, env='test', auth_enabled=True,
                                                               auth_agent_token='read-only-test-token')
    with TestClient(app) as http:
        assert http.get('/trading/contracts/market-depth-venues').status_code == 401
        response = http.get('/trading/contracts/market-depth-venues', headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200 and response.json()['venues'][0]['exchange'] == 'NYSE'


async def test_venue_catalog_rejects_broker_replacement_and_reuse():
    from ib_async import IB
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    broker = client.ib
    async def venues():
        client._ib = IB()
        return []
    broker.reqMktDepthExchangesAsync = venues
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.market_depth_venues()
    with pytest.raises(TradingValidationError, match='client changed'):
        await client.market_depth_venues()
