import asyncio
from types import SimpleNamespace

import pytest
from ib_async import Contract

from app.core.config import Settings
from app.services.ib_client import IBGatewayClient


class Event:
    def __init__(self): self.handlers = []
    def connect(self, handler): self.handlers.append(handler)
    def disconnect(self, handler): self.handlers.remove(handler)
    def emit(self, *args):
        for handler in list(self.handlers):
            handler(*args)


class Bars(list):
    def __init__(self, request_id, values=()):
        super().__init__(values)
        self.reqId = request_id


async def setup_client(handler):
    client = IBGatewayClient(Settings(env='test'))
    event = Event()
    modes = []
    async def connected(): pass
    async def historical(contract, **kwargs): return await handler(event, len(modes))
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client._ib = SimpleNamespace(errorEvent=event, reqMarketDataType=modes.append, reqHistoricalDataAsync=historical)
    return client, modes, event


async def request(client):
    return await client.request_historical_bars(Contract(symbol='ABC', exchange='SMART'), symbol='ABC',
        timeframe='1 day', duration='1 D', what_to_show='TRADES', use_rth=True)


@pytest.mark.asyncio
async def test_only_matching_request_errors_are_reported_without_broker_payload():
    async def handler(event, call):
        event.emit(999, 162, 'unrelated private account', None)
        event.emit(call, 200, 'sensitive broker payload', None)
        return Bars(call)
    client, modes, event = await setup_client(handler)
    with pytest.raises(ValueError) as error:
        await request(client)
    assert 'code 200' in str(error.value) and '162' not in str(error.value)
    assert 'sensitive' not in str(error.value) and 'account' not in str(error.value)
    assert modes == [1, 3] and not event.handlers


@pytest.mark.asyncio
async def test_unrelated_error_does_not_explain_empty_request_and_delayed_is_attempted_once():
    async def handler(event, call):
        event.emit(999, 162, 'Trading TWS session is connected from a different IP address', None)
        if call == 1:
            raise RuntimeError('private broker error')
        return Bars(call)
    client, modes, event = await setup_client(handler)
    with pytest.raises(ValueError) as error:
        await request(client)
    assert 'different-IP' not in str(error.value) and 'private' not in str(error.value)
    assert modes == [1, 3] and not event.handlers


@pytest.mark.asyncio
async def test_delayed_bars_succeed_after_a_broker_rejection():
    async def handler(event, call):
        if call == 1:
            event.emit(call, 200, 'details', None)
            return Bars(call)
        return Bars(call, ['bar'])
    client, modes, _ = await setup_client(handler)
    assert await request(client) == ['bar'] and modes == [1, 3]


@pytest.mark.parametrize('error_code', [162, 200])
@pytest.mark.asyncio
async def test_matching_invalidating_error_discards_partial_bars_and_retries_delayed(error_code):
    async def handler(event, call):
        if call == 1:
            event.emit(call, error_code, 'private partial-history details', None)
            return Bars(call, ['incomplete-live-bar'])
        return Bars(call, ['delayed-bar'])

    client, modes, event = await setup_client(handler)
    assert await request(client) == ['delayed-bar']
    assert modes == [1, 3] and not event.handlers


@pytest.mark.parametrize('error_code', [162, 200])
@pytest.mark.asyncio
async def test_matching_invalidating_error_never_returns_partial_bars(error_code):
    async def handler(event, call):
        event.emit(call, error_code, 'private partial-history details', None)
        return Bars(call, ['incomplete-bar'])

    client, modes, event = await setup_client(handler)
    with pytest.raises(ValueError, match=f'code {error_code}') as error:
        await request(client)
    assert 'incomplete-bar' not in str(error.value)
    assert 'private' not in str(error.value)
    assert modes == [1, 3] and not event.handlers


@pytest.mark.asyncio
async def test_historical_ip_conflict_remains_actionable_without_logging_payload(caplog):
    import logging
    secret = 'PRIVATE_BROKER_CANARY_0123456789'
    async def handler(event, call):
        event.emit(call, 162, 'Trading TWS session is connected from a different IP address ' + secret, None)
        return Bars(call)
    client, _, _ = await setup_client(handler)
    with caplog.at_level(logging.WARNING, logger='uvicorn.app.ib'):
        with pytest.raises(ValueError, match='different-IP') as error:
            await request(client)
    assert secret not in str(error.value)
    assert secret not in caplog.text


async def test_replaced_broker_never_leaks_listener_or_retries_on_new_client():
    from app.core.errors import TradingValidationError
    calls = []
    client, modes, event = await setup_client(lambda *_: None)
    old_broker = client.ib
    async def historical(_contract, **_kwargs):
        calls.append(True)
        client._ib = SimpleNamespace()
        return Bars(1, ['bar'])
    old_broker.reqHistoricalDataAsync = historical
    with pytest.raises(TradingValidationError, match='session changed'):
        await request(client)
    assert calls == [True] and modes == [1] and not event.handlers


@pytest.mark.asyncio
async def test_concurrent_historical_errors_are_correlated_to_each_request():
    arrivals = 0
    both_attached = asyncio.Event()

    async def handler(event, call):
        nonlocal arrivals
        if call in (1, 2):
            arrivals += 1
            if arrivals == 2:
                # Both request listeners are attached before the broker sends
                # either error; each listener will observe both callbacks.
                event.emit(1, 200, 'private details for first request', None)
                event.emit(2, 162, 'private details for second request', None)
                both_attached.set()
            await both_attached.wait()
            return Bars(call)
        raise RuntimeError('private fallback failure')

    client, modes, event = await setup_client(handler)
    first, second = await asyncio.gather(
        request(client),
        request(client),
        return_exceptions=True,
    )

    assert isinstance(first, ValueError)
    assert isinstance(second, ValueError)
    assert 'code 200' in str(first) and 'code 162' not in str(first)
    assert 'code 162' in str(second) and 'code 200' not in str(second)
    assert 'private' not in str(first) + str(second)
    assert modes == [1, 1, 3, 3]
    assert not event.handlers


@pytest.mark.asyncio
async def test_error_callback_overflow_rejects_even_successful_bars():
    from app.core.errors import TradingValidationError
    async def handler(event, call):
        for request_id in range(257):
            event.emit(request_id, 162, "private", None)
        return Bars(999, [object()])
    client, modes, event = await setup_client(handler)
    with pytest.raises(TradingValidationError, match="safe limit"):
        await request(client)
    assert not event.handlers and len(modes) == 1


@pytest.mark.asyncio
async def test_missing_broker_error_text_is_safe_and_correlated():
    async def handler(event, call):
        event.emit(call, 200, None, None)
        return Bars(call)
    client, modes, event = await setup_client(handler)
    with pytest.raises(ValueError, match="200"):
        await request(client)
    assert not event.handlers
