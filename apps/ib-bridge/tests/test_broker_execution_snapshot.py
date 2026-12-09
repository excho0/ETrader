import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from eventkit import Event

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def fill(account='DU1', execution_id='e.01', price=-2.5):
    return SimpleNamespace(contract=SimpleNamespace(secType='FUT', conId=123, symbol='ABC', currency='USD', multiplier='100'),
        execution=SimpleNamespace(acctNumber=account, execId=execution_id, clientId=4, orderId=10, permId=12,
                                  orderRef='ref', shares=2, price=price, side='BOT', time=datetime(2026, 12, 8, tzinfo=UTC)))


def fake_service(rows, accounts=('DU1',)):
    service = TradingService(Settings(env='test'))
    async def managed(): return list(accounts)
    async def snapshot(*, account): return rows, True
    service._client = SimpleNamespace(managed_accounts=managed, request_execution_snapshot=snapshot,
                                      _session_generation=1, is_connected=lambda: True, connected_mode='paper', ib=object())
    return service


async def test_preserves_corrected_executions_and_signed_prices():
    service = fake_service([fill(execution_id='e.01'), fill(execution_id='e.02', price=0)])
    result = await service.get_broker_execution_snapshot()
    assert [item.execution_id for item in result.executions] == ['e.01', 'e.02']
    assert [item.price for item in result.executions] == ['-2.5', '0']
    assert result.executions[0].multiplier == '100' and result.observed_count == 2
    assert not result.history_complete and not result.authorizes_trading and not result.truncated


async def test_scope_validation_and_account_change_fail_closed():
    service = fake_service([fill(account='DU2')])
    with pytest.raises(TradingValidationError, match='mismatched account'):
        await service.get_broker_execution_snapshot()
    service = fake_service([], accounts=('DU1', 'DU2'))
    with pytest.raises(TradingValidationError, match='Select'):
        await service.get_broker_execution_snapshot()
    calls = 0
    async def changing():
        nonlocal calls
        calls += 1
        return ['DU1'] if calls == 1 else ['DU1', 'DU2']
    service = fake_service([])
    service._client.managed_accounts = changing
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_broker_execution_snapshot()


@pytest.mark.parametrize('bad', [float('nan'), float('inf')])
async def test_invalid_price_and_duplicate_execution_id_rejected(bad):
    with pytest.raises(TradingValidationError, match='invalid quantity or price'):
        await fake_service([fill(price=bad)]).get_broker_execution_snapshot()
    with pytest.raises(TradingValidationError, match='duplicate execution IDs'):
        await fake_service([fill(), fill()]).get_broker_execution_snapshot()


async def test_snapshot_limit_is_explicit():
    result = await fake_service([fill(execution_id=f'e.{i}') for i in range(2001)]).get_broker_execution_snapshot()
    assert len(result.executions) == 2000 and result.observed_count == 2001 and result.truncated


class FakeWrapper:
    def __init__(self): self.futures = {}
    def startReq(self, key):
        self.futures[key] = asyncio.get_running_loop().create_future()
        return self.futures[key]


class FakeWire:
    def __init__(self, owner, mode):
        self.owner, self.mode, self.request = owner, mode, None
        self.decoder = SimpleNamespace(handlers={11: lambda _fields: None})
    def getReqId(self): return 88
    def serverVersion(self): return 178
    def reqExecutions(self, req_id, query):
        self.request = (req_id, query)
        if self.mode == 'error':
            self.owner.wrapper.futures[req_id].set_result([])
            self.owner.errorEvent.emit(req_id, 200, 'sensitive broker error', None)
        elif self.mode == 'success':
            self.owner.errorEvent.emit(999, 200, 'unrelated', None)
            self.owner.wrapper.futures[req_id].set_result([fill()])


def wire_client(mode):
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.01))
    ib = SimpleNamespace(wrapper=FakeWrapper(), errorEvent=Event(), isConnected=lambda: True)
    ib.client = FakeWire(ib, mode)
    client._ib, client._session_generation = ib, 1
    return client


async def test_correlates_broker_errors_and_sends_account_filter():
    client = wire_client('success')
    rows, revision_supported = await client.request_execution_snapshot(account='DU1')
    assert revision_supported is True and len(rows) == 1 and client._ib.client.request[1].acctCode == 'DU1'
    client = wire_client('error')
    with pytest.raises(TradingConnectionError, match='rejected') as exc:
        await client.request_execution_snapshot(account='DU1')
    assert 'sensitive broker error' not in str(exc.value)
    with pytest.raises(TradingConnectionError, match='reconnect'):
        await client.request_execution_snapshot(account='DU1')


def valid_execution_fields(req_id):
    return ['11', str(req_id), '10', '123', 'ABC', 'FUT', '202612', '0', '', '100',
            'GLOBEX', 'USD', 'ABCZ6', 'ABC', 'e.01', '20261208 12:00:00', 'DU1',
            'GLOBEX', 'BOT', '2', '2.5', '12', '4', '0', '2', '2.5', 'ref', '', '0', '', '1']


async def test_malformed_execution_callback_rejects_partial_snapshot_without_logging(caplog):
    from ib_async import IB

    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.01))
    ib = IB()
    ib.client.getReqId = lambda: 88
    ib.client.serverVersion = lambda: 177
    ib.isConnected = lambda: True
    decoder = ib.client.decoder
    original_handler = decoder.handlers[11]

    def request(req_id, _query):
        decoder.interpret(valid_execution_fields(req_id))
        decoder.interpret(['11', str(req_id), '10', 'PRIVATE_MALFORMED_ROW'])
        decoder.interpret(['55', '1', str(req_id)])

    ib.client.reqExecutions = request
    client._ib, client._session_generation = ib, 1
    with pytest.raises(TradingConnectionError, match='malformed execution callback'):
        await client.request_execution_snapshot(account='DU1')
    assert decoder.handlers[11] is original_handler
    assert 'PRIVATE_MALFORMED_ROW' not in caplog.text
    with pytest.raises(TradingConnectionError, match='reconnect'):
        await client.request_execution_snapshot(account='DU1')


async def test_timeout_keeps_request_registered_and_blocks_retry():
    client = wire_client('timeout')
    with pytest.raises(asyncio.TimeoutError):
        await client.request_execution_snapshot(account='DU1')
    assert 88 in client._ib.wrapper.futures
    with pytest.raises(TradingConnectionError, match='reconnect'):
        await client.request_execution_snapshot(account='DU1')


def test_http_snapshot_requires_scoped_token():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings

    service = fake_service([])
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(env='test', auth_enabled=True,
        auth_agent_token='agent-test-token', auth_execute_token='execution-test-token')
    with TestClient(app) as client:
        assert client.get('/trading/orders/executions/broker-snapshot').status_code == 401
        assert client.get('/trading/orders/executions/broker-snapshot', headers={'Authorization': 'Bearer invalid'}).status_code == 401
        response = client.get('/trading/orders/executions/broker-snapshot', headers={'Authorization': 'Bearer agent-test-token'})
        assert response.status_code == 200
        assert response.json()['history_complete'] is False and response.json()['authorizes_trading'] is False


async def test_repeated_snapshot_is_rate_limited_on_same_client():
    client = wire_client('success')
    await client.request_execution_snapshot(account='DU1')
    with pytest.raises(TradingValidationError, match='rate limited'):
        await client.request_execution_snapshot(account='DU1')


async def test_snapshot_rejects_reconnect_during_request():
    service = fake_service([])
    async def snapshot(*, account):
        service._client._session_generation += 1
        return [], True
    service._client.request_execution_snapshot = snapshot
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_broker_execution_snapshot()


async def test_old_protocol_does_not_claim_price_revision_is_final():
    row = fill()
    row.execution.pendingPriceRevision = False
    service = fake_service([row])
    async def old_snapshot(*, account): return [row], False
    service._client.request_execution_snapshot = old_snapshot
    assert (await service.get_broker_execution_snapshot()).executions[0].pending_price_revision is None
    client = wire_client('success')
    client._ib.client.serverVersion = lambda: 177
    _, supported = await client.request_execution_snapshot(account='DU1')
    assert supported is False


async def test_option_and_supplied_combo_leg_metadata_are_observations_only():
    option = fill(execution_id='opt.01')
    option.contract.secType = 'OPT'
    option.contract.strike = 123.5
    option.contract.right = 'P'
    option.execution.modelCode = 'model-1'
    combo = fill(execution_id='combo.01')
    combo.contract.secType = 'BAG'
    combo.contract.comboLegs = [SimpleNamespace(conId=i + 1, ratio=1, action='BUY', exchange='SMART',
        openClose=0, shortSaleSlot=0, designatedLocation='', exemptCode=-1) for i in range(17)]
    missing = fill(execution_id='missing.01')
    missing.contract.secType = 'BAG'
    result = await fake_service([option, combo, missing]).get_broker_execution_snapshot()
    first, second, third = result.executions
    assert first.strike == '123.5' and first.right == 'P' and first.model_code == 'model-1'
    assert second.combo_legs_observed_count == 17 and len(second.combo_legs) == 16 and second.combo_legs_truncated
    assert second.combo_legs[0].contract_id == 1 and second.combo_legs[0].action == 'BUY'
    assert third.combo_legs_observed_count is None and third.combo_legs == []
    assert 'may be missing or incomplete' in result.notice
    assert not result.history_complete and not result.authorizes_trading


@pytest.mark.parametrize(('sec_type','raw','expected'), [
    ('STK', 0, None), ('OPT', 0, '0'), ('FOP', -2.5, '-2.5'),
    ('FUT', float('nan'), None), ('OPT', 1.7976931348623157e308, None), ('OPT', True, None),
])
async def test_strike_metadata_does_not_turn_defaults_or_sentinels_into_values(sec_type, raw, expected):
    row = fill()
    row.contract.secType, row.contract.strike = sec_type, raw
    result = await fake_service([row]).get_broker_execution_snapshot()
    assert result.executions[0].strike == expected


async def test_snapshot_rejects_unknown_or_changing_broker_mode():
    service = fake_service([])
    service._client.connected_mode = None
    with pytest.raises(TradingValidationError, match='mode is unavailable'):
        await service.get_broker_execution_snapshot()
    service = fake_service([])
    async def snapshot(*, account):
        service._client.connected_mode = 'live'
        return [], True
    service._client.request_execution_snapshot = snapshot
    with pytest.raises(TradingValidationError, match='mode changed'):
        await service.get_broker_execution_snapshot()


async def test_request_rejects_replacement_and_disconnects_original_error_listener():
    client = wire_client('timeout')
    client._settings.ib_request_timeout_seconds = 1
    original = client._ib
    task = asyncio.create_task(client.request_execution_snapshot(account='DU1'))
    await asyncio.sleep(0)
    assert len(original.errorEvent) == 1
    replacement = SimpleNamespace(errorEvent=Event(), isConnected=lambda: True)
    client._ib = replacement
    original.wrapper.futures[88].set_result([fill()])
    with pytest.raises(TradingConnectionError, match='session changed'):
        await task
    assert len(original.errorEvent) == 0 and len(replacement.errorEvent) == 0
    assert client._execution_snapshot_poisoned_generation == 1


async def test_cancel_after_replacement_cleans_original_listener_and_poisoned_request():
    client = wire_client('timeout')
    client._settings.ib_request_timeout_seconds = 1
    original = client._ib
    task = asyncio.create_task(client.request_execution_snapshot(account='DU1'))
    await asyncio.sleep(0)
    replacement = SimpleNamespace(errorEvent=Event(), isConnected=lambda: True)
    client._ib = replacement
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(original.errorEvent) == 0 and len(replacement.errorEvent) == 0
    assert 88 in original.wrapper.futures
    assert client._execution_snapshot_poisoned_generation == 1


@pytest.mark.parametrize('phase', ['request', 'account_recheck'])
async def test_service_rejects_broker_replacement_even_with_same_generation(phase):
    service = fake_service([])
    if phase == 'request':
        async def snapshot(*, account):
            service._client.ib = object()
            return [], True
        service._client.request_execution_snapshot = snapshot
    else:
        calls = 0
        async def managed():
            nonlocal calls
            calls += 1
            if calls == 2:
                service._client.ib = object()
            return ['DU1']
        service._client.managed_accounts = managed
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_broker_execution_snapshot()


async def test_late_old_connection_error_does_not_poison_reconnected_request():
    client = wire_client('timeout')
    client._settings.ib_request_timeout_seconds = 1
    original = client._ib
    first = asyncio.create_task(client.request_execution_snapshot(account='DU1'))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    replacement = SimpleNamespace(wrapper=FakeWrapper(), errorEvent=Event(), isConnected=lambda: True)
    replacement.client = FakeWire(replacement, 'timeout')
    client._ib = replacement
    client._session_generation = 2
    client._execution_snapshot_last_request = None  # Model the elapsed rate-limit interval.
    second = asyncio.create_task(client.request_execution_snapshot(account='DU1'))
    await asyncio.sleep(0)
    original.errorEvent.emit(88, 200, 'late old error', None)
    replacement.wrapper.futures[88].set_result([fill()])
    result, revision_supported = await second
    assert len(result) == 1 and revision_supported
    assert len(original.errorEvent) == len(replacement.errorEvent) == 0
