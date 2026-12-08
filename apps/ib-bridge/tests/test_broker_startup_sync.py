import asyncio
from types import SimpleNamespace

import pytest
from ib_async import IB

from app.core.config import Settings
from app.services.ib_client import IBGatewayClient


async def test_primary_connection_requests_strict_startup_sync():
    client = IBGatewayClient(Settings(env='test'))
    captured = {}
    async def probe_socket(**kwargs):
        return None
    async def connect(host, port, **kwargs):
        captured.update(kwargs)
    client.probe_socket = probe_socket
    client.connection_candidates = lambda: [{'backend':'tws', 'mode':'paper', 'host':'localhost', 'port':7497}]
    client._ib = SimpleNamespace(connectAsync=connect)
    await client._connect_once()
    assert captured['raiseSyncErrors'] is True and client.connected_mode == 'paper'


async def test_failed_startup_does_not_record_connected_target():
    client = IBGatewayClient(Settings(env='test'))
    async def probe_socket(**kwargs):
        return None
    async def connect(host, port, **kwargs):
        assert kwargs['raiseSyncErrors'] is True
        raise ConnectionError('private broker detail')
    client.probe_socket = probe_socket
    client.connection_candidates = lambda: [{'backend':'tws', 'mode':'paper', 'host':'localhost', 'port':7497}]
    client._ib = SimpleNamespace(connectAsync=connect)
    with pytest.raises(ConnectionError) as exc:
        await client._connect_once()
    assert 'private broker detail' not in str(exc.value)
    assert client.connected_mode is None and client.connected_host is None and client.connected_port is None
    assert client._session_generation == 0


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
