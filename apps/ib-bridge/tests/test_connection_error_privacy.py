from types import SimpleNamespace
import traceback

import pytest

from app.core.config import Settings
from app.core.error_privacy import connection_failure_category
from app.core.errors import TradingConnectionError
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


SECRET = 'PRIVATE_BROKER_CANARY_0123456789'


@pytest.mark.parametrize(('error', 'category'), [
    (TimeoutError(SECRET), 'Connection timed out'),
    (ConnectionRefusedError(SECRET), 'Connection refused'),
    (ConnectionError(SECRET), 'Connection failed'),
    (OSError(SECRET), 'Network error'),
    (ValueError(SECRET), 'Connection or broker operation failed'),
])
def test_exception_categories_do_not_copy_messages(error, category):
    assert connection_failure_category(error) == category
    assert TradingService._format_exception_detail(error) == category


@pytest.mark.asyncio
async def test_broker_connection_failure_does_not_retain_raw_exception():
    client = IBGatewayClient(Settings(env='test', ib_target_mode='paper'))
    async def fail(**kwargs): raise ConnectionRefusedError(SECRET)
    client.probe_socket = fail
    client._ib = SimpleNamespace(disconnect=lambda: None)
    with pytest.raises(ConnectionError, match='Connection refused') as error:
        await client._connect_once()
    assert SECRET not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize('step', ['tcp', 'broker'])
async def test_probe_and_connect_hide_third_party_exception_text(step):
    service = TradingService(Settings(env='test'))
    connect_called = False
    async def socket(**kwargs):
        if step == 'tcp':
            raise TimeoutError(SECRET)
    async def connect():
        nonlocal connect_called
        connect_called = True
        raise RuntimeError(SECRET)
    async def ensure(): raise RuntimeError(SECRET)
    client = SimpleNamespace(is_connected=lambda: False,
        connection_candidates=lambda: [{'backend': 'tws', 'mode': 'paper',
                                        'host': '127.0.0.1', 'port': 7497}],
        connected_host=None, connected_port=None, probe_socket=socket,
        connect=connect, ensure_connected=ensure)
    service._client = client
    result = await service.probe()
    assert SECRET not in result.model_dump_json()
    assert result.handshake_error
    assert len(result.targets) == 1
    assert result.targets[0].tcp_reachable is (step == 'broker')
    assert connect_called is False
    with pytest.raises(TradingConnectionError) as error:
        await service.ensure_connected()
    assert SECRET not in str(error.value)


@pytest.mark.asyncio
async def test_probe_reports_each_endpoint_without_starting_a_broker_session():
    service = TradingService(Settings(env='test'))
    candidates = [
        {'backend': 'gateway', 'mode': 'paper', 'host': 'ib-gateway', 'port': 4002},
        {'backend': 'tws', 'mode': 'paper', 'host': 'ib-tws', 'port': 7499},
    ]
    attempted: list[tuple[str, int]] = []
    connect_called = False

    async def socket(**kwargs):
        target = (kwargs['host'], kwargs['port'])
        attempted.append(target)
        if target[0] == 'ib-gateway':
            raise OSError(SECRET)

    async def connect():
        nonlocal connect_called
        connect_called = True

    client = SimpleNamespace(
        is_connected=lambda: False,
        connection_candidates=lambda: candidates,
        connected_host=None,
        connected_port=None,
        probe_socket=socket,
        connect=connect,
    )
    service._client = client

    result = await service.probe()

    assert attempted == [('ib-gateway', 4002), ('ib-tws', 7499)]
    assert [(target.backend, target.tcp_reachable) for target in result.targets] == [
        ('gateway', False), ('tws', True),
    ]
    assert result.tcp_reachable is True
    assert result.ib_connected is False
    assert result.handshake_error == 'api_handshake_not_established'
    assert connect_called is False
    assert SECRET not in result.model_dump_json()


@pytest.mark.asyncio
async def test_probe_reports_all_unreachable_endpoints_without_connecting():
    service = TradingService(Settings(env='test'))
    candidates = [
        {'backend': 'gateway', 'mode': 'paper', 'host': 'ib-gateway', 'port': 4002},
        {'backend': 'tws', 'mode': 'paper', 'host': 'ib-tws', 'port': 7499},
    ]
    attempted: list[tuple[str, int]] = []

    async def socket(**kwargs):
        attempted.append((kwargs['host'], kwargs['port']))
        raise TimeoutError(SECRET)

    async def unexpected_connect():
        raise AssertionError('connect must not run when no endpoint is TCP reachable')

    service._client = SimpleNamespace(
        is_connected=lambda: False,
        connection_candidates=lambda: candidates,
        connected_host=None,
        connected_port=None,
        probe_socket=socket,
        connect=unexpected_connect,
    )

    result = await service.probe()

    assert attempted == [('ib-gateway', 4002), ('ib-tws', 7499)]
    assert result.tcp_reachable is False
    assert result.ib_connected is False
    assert result.handshake_error == 'tcp_probe_failed: no configured broker endpoint is reachable'
    assert [target.error for target in result.targets] == ['Connection timed out', 'Connection timed out']
    assert SECRET not in result.model_dump_json()


@pytest.mark.asyncio
async def test_connection_exception_does_not_chain_private_broker_error():
    service = TradingService(Settings(env='test'))
    async def ensure(): raise RuntimeError(SECRET)
    service._client = SimpleNamespace(ensure_connected=ensure)
    with pytest.raises(TradingConnectionError) as error:
        await service.ensure_connected()
    rendered = ''.join(traceback.format_exception(error.value))
    assert SECRET not in rendered
    assert error.value.__cause__ is None and error.value.__context__ is None


async def test_readiness_log_does_not_include_broker_error(caplog):
    service = TradingService(Settings(env='test'))
    service._approval_queue_count = lambda: 0
    async def accounts(): raise RuntimeError(SECRET)
    service._client = SimpleNamespace(is_connected=lambda: True, managed_accounts=accounts,
        _session_generation=1, connected_mode='paper', connected_host='127.0.0.1', connected_port=7497,
        connection_candidates=lambda: [{'host': '127.0.0.1', 'port': 7497}])
    result = await service.readiness()
    assert result.status == 'degraded'
    assert SECRET not in caplog.text
    assert caplog.records
