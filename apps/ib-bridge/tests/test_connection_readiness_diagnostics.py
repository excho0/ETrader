import asyncio
from contextlib import nullcontext

import pytest

from app.core.config import get_settings
from app.core.errors import TradingConnectionError
from app.services import ib_client as ib_client_module
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def test_connection_diagnostics_report_only_safe_stage_and_category(monkeypatch):
    client = IBGatewayClient(get_settings())

    async def reachable_socket(**_kwargs):
        return None

    class FakeBroker:
        async def connectAsync(self, *_args, **_kwargs):
            raise TimeoutError('private broker response and account details')

        def disconnect(self):
            return None

    monkeypatch.setattr(client, 'connection_candidates', lambda: [
        {'backend': 'tws', 'mode': 'paper', 'host': 'ib-tws', 'port': 7499},
    ])
    monkeypatch.setattr(client, 'probe_socket', reachable_socket)
    monkeypatch.setattr(ib_client_module, 'guard_startup_sync', lambda *_args, **_kwargs: nullcontext())
    client._ib = FakeBroker()

    with pytest.raises(ConnectionError):
        asyncio.run(client._connect_once())

    assert client.last_connection_failure_stage == 'broker_api_connect_or_startup_sync'
    assert client.last_connection_failure_category == 'Connection timed out'
    assert 'private broker response' not in client.last_connection_failure_category


def test_tcp_probe_failure_is_distinguished_from_broker_api_failure(monkeypatch):
    client = IBGatewayClient(get_settings())

    async def refused_socket(**_kwargs):
        raise ConnectionRefusedError('private endpoint detail')

    class FakeBroker:
        def disconnect(self):
            return None

    monkeypatch.setattr(client, 'connection_candidates', lambda: [
        {'backend': 'tws', 'mode': 'paper', 'host': 'ib-tws', 'port': 7499},
    ])
    monkeypatch.setattr(client, 'probe_socket', refused_socket)
    client._ib = FakeBroker()

    with pytest.raises(ConnectionError):
        asyncio.run(client._connect_once())

    assert client.last_connection_failure_stage == 'tcp_probe'
    assert client.last_connection_failure_category == 'Connection refused'


def test_local_client_prepare_failure_is_not_misattributed_to_socket(monkeypatch):
    client = IBGatewayClient(get_settings())

    async def reachable_socket(**_kwargs):
        return None

    class FakeBroker:
        def disconnect(self):
            return None

    class BrokenGuard:
        def restore(self):
            raise RuntimeError('private decoder state')

    monkeypatch.setattr(client, 'connection_candidates', lambda: [
        {'backend': 'tws', 'mode': 'paper', 'host': 'ib-tws', 'port': 7499},
    ])
    monkeypatch.setattr(client, 'probe_socket', reachable_socket)
    client._ib = FakeBroker()
    client._risk_position_cache_guard = BrokenGuard()

    with pytest.raises(ConnectionError):
        asyncio.run(client._connect_once())

    assert client.last_connection_failure_stage == 'local_client_prepare'
    assert client.last_connection_failure_category == 'Connection or broker operation failed'


def test_readiness_exposes_only_sanitized_connection_diagnostic():
    settings = get_settings().model_copy(update={'env': 'test', 'auto_connect_on_startup': False})
    service = TradingService(settings)

    class DisconnectedClient:
        last_connection_failure_stage = 'broker_api_connect_or_startup_sync'
        last_connection_failure_category = 'Connection timed out'
        connected_mode = None
        connected_host = None
        connected_port = None

        def is_connected(self):
            return False

        async def ensure_connected(self):
            raise TradingConnectionError('sensitive broker message must not be exposed')

        def connection_candidates(self):
            return [{'host': 'ib-tws', 'port': 7499}]

    service._client = DisconnectedClient()
    service._approval_queue_count = lambda: 0

    response = asyncio.run(service.readiness())
    assert response.connection_failure_stage == 'broker_api_connect_or_startup_sync'
    assert response.connection_failure_category == 'Connection timed out'
    assert 'sensitive broker message' not in response.model_dump_json()


def test_connected_client_without_market_data_guard_is_not_healthy():
    from types import SimpleNamespace

    from app.core.config import Settings
    from app.services.ib_client import IBGatewayClient

    client = IBGatewayClient(Settings(env='test'))
    client._ib = SimpleNamespace(isConnected=lambda: True)
    client._connected_mode = 'paper'

    assert client.is_connected()
    assert client.market_data_observation_healthy is False
