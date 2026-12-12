from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ib_async import DeltaNeutralContract

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.bounded_execution_collector import BoundedExecutions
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
    assert result.possible_correction_groups == [['e.01', 'e.02']]
    assert not result.history_complete and not result.authorizes_trading and not result.truncated


async def test_correction_grouping_requires_matching_order_and_contract_identity():
    rows = [fill(execution_id='e.01'), fill(execution_id='e.02')]
    other_order = fill(execution_id='e.03')
    other_order.execution.orderId = 11
    other_contract = fill(execution_id='e.04')
    other_contract.contract.conId = 456
    unrelated_root = fill(execution_id='x.02')
    result = await fake_service(rows + [other_order, other_contract, unrelated_root]).get_broker_execution_snapshot()
    assert result.possible_correction_groups == [['e.01', 'e.02']]
    assert len(result.executions) == 5
    assert [row.execution_id for row in result.executions] == ['e.01', 'e.02', 'e.03', 'e.04', 'x.02']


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


async def test_bounded_snapshot_reports_count_as_lower_bound():
    rows = (fill(execution_id='e.01'), fill(execution_id='e.02'),
            *(fill(execution_id=f'x{i}.01') for i in range(1998)))
    service = fake_service([])
    async def snapshot(*, account):
        return BoundedExecutions(rows, 2001, True), True
    service._client.request_execution_snapshot = snapshot
    result = await service.get_broker_execution_snapshot()
    assert len(result.executions) == 2000 and result.observed_count == 2001
    assert result.truncated and result.observed_count_is_lower_bound
    assert result.possible_correction_groups == [['e.01', 'e.02']]
    assert not result.history_complete and not result.authorizes_trading


async def test_bounded_snapshot_exposes_requested_history_window():
    requested_since = datetime(2026, 12, 3, 12, 30, tzinfo=UTC)
    service = fake_service([])
    async def snapshot(*, account):
        return BoundedExecutions((), 0, False, requested_since), True
    service._client.request_execution_snapshot = snapshot
    result = await service.get_broker_execution_snapshot()
    assert result.requested_since == requested_since
    assert not result.history_complete and not result.authorizes_trading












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


async def test_preserves_delta_neutral_contract_metadata_without_authorizing_trading():
    row = fill(execution_id='delta-neutral.01')
    row.contract.deltaNeutralContract = DeltaNeutralContract(conId=456, delta=0.35, price=12.5)

    result = await fake_service([row]).get_broker_execution_snapshot()

    assert result.executions[0].delta_neutral.contract_id == 456
    assert result.executions[0].delta_neutral.delta == 0.35
    assert result.executions[0].delta_neutral.price == 12.5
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
