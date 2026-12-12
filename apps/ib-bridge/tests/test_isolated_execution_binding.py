import asyncio
from types import SimpleNamespace

import pytest
from ib_async import IB, StartupFetch, StartupFetchALL

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.bounded_execution_collector import BoundedExecutions
from app.services.ib_client import IBGatewayClient


def client(observer_id=42):
    result = IBGatewayClient(Settings(env='test', ib_client_id=11, ib_execution_observer_client_id=observer_id))
    result._ib = SimpleNamespace(isConnected=lambda: True)
    result._session_generation = 1
    result._connected_host, result._connected_port, result._connected_mode = 'localhost', 7497, 'paper'
    return result


async def test_primary_connection_keeps_other_startup_fetches_without_execution_history():
    c = client()
    broker = IB()
    c._ib = broker
    captured = {}
    async def probe_socket(**kwargs):
        return None
    async def connect(host, port, **kwargs):
        captured.update(kwargs)
        broker.connectedEvent.emit()
    c.probe_socket = probe_socket
    c.connection_candidates = lambda: [{'backend': 'tws', 'mode': 'paper', 'host': 'localhost', 'port': 7497}]
    broker.connectAsync = connect
    await c._connect_once()
    fetch = captured['fetchFields']
    assert not (fetch & StartupFetch.EXECUTIONS)
    assert fetch == StartupFetchALL & ~StartupFetch.EXECUTIONS
    assert c.connected_mode == 'paper' and c._session_generation == 2


async def test_pinned_library_honors_startup_execution_exclusion(monkeypatch):
    broker = IB()
    calls = []
    async def connect(*args, **kwargs):
        return None
    async def requested(name, *args):
        calls.append(name)
        return []
    monkeypatch.setattr(broker.client, 'connectAsync', connect)
    monkeypatch.setattr(broker.client, 'getAccounts', lambda: ['DU1'])
    monkeypatch.setattr(broker.client, 'serverVersion', lambda: 178)
    monkeypatch.setattr(broker.client, 'isReady', lambda: True)
    for method in ('reqPositionsAsync', 'reqOpenOrdersAsync', 'reqCompletedOrdersAsync',
                   'reqAccountUpdatesAsync', 'reqAccountUpdatesMultiAsync', 'reqExecutionsAsync'):
        async def capture(*args, method=method):
            return await requested(method, *args)
        monkeypatch.setattr(broker, method, capture)
    async def capture_open_orders():
        return await requested('open orders')
    monkeypatch.setattr(broker, '_startupOpenOrdersAsync', capture_open_orders)
    await broker.connectAsync('localhost', 7497, clientId=11, readonly=False,
                              fetchFields=StartupFetchALL & ~StartupFetch.EXECUTIONS)
    assert 'reqExecutionsAsync' not in calls
    assert {'reqPositionsAsync', 'open orders', 'reqCompletedOrdersAsync',
            'reqAccountUpdatesAsync', 'reqAccountUpdatesMultiAsync'} <= set(calls)


@pytest.mark.parametrize('observer_id', [None, 11])
async def test_missing_or_colliding_client_id_fails_before_observation(observer_id, monkeypatch):
    async def forbidden(**kwargs):
        pytest.fail('must not open a second connection')
    monkeypatch.setattr('app.services.ib_client.observe_isolated_executions', forbidden)
    with pytest.raises(TradingValidationError, match='distinct reserved'):
        await client(observer_id).request_execution_snapshot(account='DU1')


async def test_observation_uses_primary_target_and_rate_limit(monkeypatch):
    received = {}
    async def observe(**kwargs):
        received.update(kwargs)
        return BoundedExecutions((), 0, False), True
    monkeypatch.setattr('app.services.ib_client.observe_isolated_executions', observe)
    c = client()
    result, revision = await c.request_execution_snapshot(account='DU1')
    assert not result.truncated and revision
    assert (received['host'], received['port'], received['client_id'], received['account']) == ('localhost', 7497, 42, 'DU1')
    with pytest.raises(TradingValidationError, match='rate limited'):
        await c.request_execution_snapshot(account='DU1')


@pytest.mark.parametrize('change', ['broker', 'generation', 'host', 'port', 'mode', 'disconnect'])
async def test_primary_session_change_during_observation_is_rejected(change, monkeypatch):
    c = client()
    async def observe(**kwargs):
        if change == 'broker':
            c._ib = SimpleNamespace(isConnected=lambda: True)
        if change == 'generation':
            c._session_generation += 1
        if change == 'host':
            c._connected_host = 'other'
        if change == 'port':
            c._connected_port = 4002
        if change == 'mode':
            c._connected_mode = 'live'
        if change == 'disconnect':
            c._ib.isConnected = lambda: False
        return BoundedExecutions((), 0, False), True
    monkeypatch.setattr('app.services.ib_client.observe_isolated_executions', observe)
    with pytest.raises(TradingConnectionError, match='session changed'):
        await c.request_execution_snapshot(account='DU1')


async def test_cancelled_observation_does_not_poison_primary_session(monkeypatch):
    c = client()
    started = asyncio.Event()
    async def observe(**kwargs):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr('app.services.ib_client.observe_isolated_executions', observe)
    task = asyncio.create_task(c.request_execution_snapshot(account='DU1'))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert c.is_connected() and c._session_generation == 1
