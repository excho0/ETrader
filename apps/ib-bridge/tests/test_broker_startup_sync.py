import asyncio
import struct
import pytest
from ib_async import IB, StartupFetch

from app.core.config import Settings
from app.services.ib_client import IBGatewayClient
from app.services.startup_sync_guard import guard_startup_sync


def test_pinned_ib_async_rejects_server_below_minimum_before_start_api():
    broker = IB()
    client = broker.client
    sent_messages = []
    errors = []
    client.conn.sendMsg = sent_messages.append
    client.apiError.connect(errors.append, keep_ref=True)

    # The first server frame is its NUL-terminated version and connection time.
    handshake = b"203\0server-time\0"
    client._onSocketHasData(struct.pack(">I", len(handshake)) + handshake)

    assert client.serverVersion() == 0
    assert not client.isConnected()
    assert sent_messages == []
    assert len(errors) == 1
    assert "203" in errors[0] and "226" in errors[0]


async def test_primary_connection_requests_strict_startup_sync():
    client = IBGatewayClient(Settings(env='test'))
    captured = {}
    async def probe_socket(**kwargs):
        return None
    async def connect(host, port, **kwargs):
        captured.update(kwargs)
        client._ib.connectedEvent.emit()
    client.probe_socket = probe_socket
    client.connection_candidates = lambda: [{'backend':'tws', 'mode':'paper', 'host':'localhost', 'port':7497}]
    client._ib.connectAsync = connect
    await client._connect_once()
    assert captured['raiseSyncErrors'] is True and client.connected_mode == 'paper'
    assert not captured['fetchFields'] & StartupFetch.EXECUTIONS


async def test_failed_startup_does_not_record_connected_target():
    client = IBGatewayClient(Settings(env='test'))
    async def probe_socket(**kwargs):
        return None
    async def connect(host, port, **kwargs):
        assert kwargs['raiseSyncErrors'] is True
        raise ConnectionError('private broker detail')
    client.probe_socket = probe_socket
    client.connection_candidates = lambda: [{'backend':'tws', 'mode':'paper', 'host':'localhost', 'port':7497}]
    client._ib.connectAsync = connect
    with pytest.raises(ConnectionError) as exc:
        await client._connect_once()
    assert 'private broker detail' not in str(exc.value)
    assert client.connected_mode is None and client.connected_host is None and client.connected_port is None
    assert client._session_generation == 0


async def test_broker_replacement_disconnects_only_original_object():
    client = IBGatewayClient(Settings(env='test'))
    original, replacement = client._ib, IB()
    disconnected = []
    events = []
    original.connectedEvent.connect(lambda: events.append(True), keep_ref=True)
    original.disconnect = lambda: disconnected.append('original')
    replacement.disconnect = lambda: disconnected.append('replacement')
    async def probe_socket(**kwargs):
        return None
    async def connect(host, port, **kwargs):
        client._ib = replacement
        original.connectedEvent.emit()
    client.probe_socket = probe_socket
    client.connection_candidates = lambda: [{'backend':'tws', 'mode':'paper', 'host':'localhost', 'port':7497}]
    original.connectAsync = connect
    with pytest.raises(ConnectionError):
        await client._connect_once()
    assert disconnected == ['original'] and not events and client._session_generation == 0


async def test_pinned_library_rejects_position_sync_timeout(monkeypatch):
    broker = IB()
    async def connect(*args, **kwargs):
        return None
    async def stalled_positions():
        await asyncio.Event().wait()
    async def empty(*args):
        return []
    monkeypatch.setattr(broker.client, 'connectAsync', connect)
    monkeypatch.setattr(broker.client, 'getAccounts', lambda: ['DU1'])
    monkeypatch.setattr(broker.client, 'serverVersion', lambda: 178)
    monkeypatch.setattr(broker.client, 'isReady', lambda: True)
    monkeypatch.setattr(broker, 'reqPositionsAsync', stalled_positions)
    for name in ('reqAccountUpdatesAsync', 'reqAccountUpdatesMultiAsync', 'reqExecutionsAsync'):
        monkeypatch.setattr(broker, name, empty)
    with pytest.raises(ConnectionError, match='positions request timed out'):
        await broker.connectAsync('localhost', 7497, clientId=11, timeout=0.01,
                                  readonly=True, raiseSyncErrors=True)


@pytest.mark.parametrize('failed_method', [
    'reqPositionsAsync', 'reqOpenOrdersAsync', 'reqCompletedOrdersAsync',
    'reqAccountUpdatesAsync', 'reqAccountUpdatesMultiAsync', 'reqExecutionsAsync',
])
async def test_non_timeout_startup_error_prevents_connected_event(monkeypatch, failed_method):
    broker = IB()
    events = []
    broker.connectedEvent.connect(lambda: events.append(True), keep_ref=True)
    async def connect(*args, **kwargs):
        return None
    monkeypatch.setattr(broker.client, 'connectAsync', connect)
    monkeypatch.setattr(broker.client, 'getAccounts', lambda: ['DU1'])
    monkeypatch.setattr(broker.client, 'serverVersion', lambda: 178)
    monkeypatch.setattr(broker.client, 'isReady', lambda: True)
    for name in ('reqPositionsAsync', 'reqOpenOrdersAsync', 'reqCompletedOrdersAsync',
                 'reqAccountUpdatesAsync', 'reqAccountUpdatesMultiAsync', 'reqExecutionsAsync'):
        async def operation(*args, name=name):
            if name == failed_method:
                raise ValueError('PRIVATE_STARTUP_DATA')
            return []
        monkeypatch.setattr(broker, name, operation)
    old_methods = {name: getattr(broker, name) for name in ('reqPositionsAsync', failed_method)}
    with pytest.raises(Exception) as exc:
        with guard_startup_sync(broker):
            await broker.connectAsync('localhost', 7497, clientId=11, timeout=1,
                                      readonly=False, raiseSyncErrors=True)
    # Execution-request errors are propagated by ib_async itself; other
    # startup request errors must be converted to a sanitized connection error.
    if failed_method != 'reqExecutionsAsync':
        assert 'PRIVATE_STARTUP_DATA' not in str(exc.value)
    assert not events
    assert all(getattr(broker, name) is method for name, method in old_methods.items())


@pytest.mark.parametrize('fail', [False, True])
async def test_concurrent_callers_wait_for_startup_even_when_socket_ready(fail):
    client = IBGatewayClient(Settings(env='test'))
    ready, release = asyncio.Event(), asyncio.Event()
    connected = False
    def is_connected():
        return connected
    client._ib.isConnected = is_connected
    async def startup():
        nonlocal connected
        connected = True
        ready.set()
        await release.wait()
        if fail:
            connected = False
            raise ConnectionError('startup failed')
        client._connected_mode = 'paper'
    client._connect_once = startup
    first = asyncio.create_task(client.ensure_connected())
    await ready.wait()
    second = asyncio.create_task(client.ensure_connected())
    await asyncio.sleep(0)
    assert not second.done() and not client.is_connected()
    release.set()
    if fail:
        for task in (first, second):
            with pytest.raises(ConnectionError, match='startup failed'):
                await task
    else:
        await asyncio.gather(first, second)
        assert client.is_connected()


async def test_cancelling_one_waiter_does_not_cancel_shared_startup():
    client = IBGatewayClient(Settings(env='test'))
    ready, release = asyncio.Event(), asyncio.Event()
    client._ib.isConnected = lambda: ready.is_set()
    async def startup():
        ready.set()
        await release.wait()
        client._connected_mode = 'paper'
    client._connect_once = startup
    first = asyncio.create_task(client.ensure_connected())
    await ready.wait()
    second = asyncio.create_task(client.ensure_connected())
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not second.done() and not client.is_connected()
    release.set()
    await second
    assert client.is_connected()


async def test_connect_waits_until_concurrent_disconnect_finishes():
    client = IBGatewayClient(Settings(env='test'))
    startup_ready, hold_startup = asyncio.Event(), asyncio.Event()
    socket_ready = False
    starts = 0
    client._ib.isConnected = lambda: socket_ready
    client._ib.disconnect = lambda: setattr_state(False)
    def setattr_state(value):
        nonlocal socket_ready
        socket_ready = value
    async def startup():
        nonlocal starts, socket_ready
        starts += 1
        socket_ready = True
        if starts == 1:
            startup_ready.set()
            await hold_startup.wait()
        client._connected_mode = 'paper'
    client._connect_once = startup
    first = asyncio.create_task(client.ensure_connected())
    await startup_ready.wait()
    stopping = asyncio.create_task(client.disconnect())
    while client._disconnect_complete.is_set():
        await asyncio.sleep(0)
    next_connection = asyncio.create_task(client.ensure_connected())
    await asyncio.sleep(0)
    assert not next_connection.done() and not client.is_connected()
    await stopping
    with pytest.raises(asyncio.CancelledError):
        await first
    await next_connection
    assert starts == 2 and client.is_connected()


async def test_guard_restores_hooks_after_cancellation():
    broker = IB()
    original_position = broker.reqPositionsAsync
    original_position_callback = broker.wrapper.position
    original_emit = broker.connectedEvent.emit
    async def attempt():
        with guard_startup_sync(broker):
            await asyncio.Event().wait()
    task = asyncio.create_task(attempt())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert broker.reqPositionsAsync == original_position
    assert broker.wrapper.position == original_position_callback
    assert broker.connectedEvent.emit == original_emit


async def test_already_failed_startup_future_is_detected_before_connected_event():
    broker = IB()
    events = []
    broker.connectedEvent.connect(lambda: events.append(True), keep_ref=True)
    def failed_positions():
        future = asyncio.get_running_loop().create_future()
        future.set_exception(ValueError('PRIVATE'))
        return future
    async def empty(*args):
        return []
    async def connect(*args, **kwargs):
        return None
    broker.client.connectAsync = connect
    broker.client.getAccounts = lambda: ['DU1']
    broker.client.serverVersion = lambda: 178
    broker.client.isReady = lambda: True
    broker.reqPositionsAsync = failed_positions
    broker.reqAccountUpdatesAsync = empty
    broker.reqAccountUpdatesMultiAsync = empty
    broker.reqExecutionsAsync = empty
    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            await broker.connectAsync('localhost', 7497, clientId=11, timeout=1,
                                      readonly=True, raiseSyncErrors=True)
    assert not events


async def test_complete_startup_has_a_single_deadline():
    client = IBGatewayClient(Settings(env='test', ib_connect_timeout_seconds=0.02))
    cancelled = asyncio.Event()

    async def probe_socket(**kwargs):
        return None

    async def connect(host, port, **kwargs):
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    client.probe_socket = probe_socket
    client.connection_candidates = lambda: [{'backend': 'tws', 'mode': 'paper', 'host': 'localhost', 'port': 7497}]
    client._ib.connectAsync = connect
    with pytest.raises(ConnectionError):
        await client._connect_once()
    assert cancelled.is_set()
    assert client._session_generation == 0
    assert client.connected_mode is None
