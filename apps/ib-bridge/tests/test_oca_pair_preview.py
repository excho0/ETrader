from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import ExecutionGuardrailsResponse, PositionExitOcaRequest, SymbolExposureResponse
from app.services.trading import TradingService


def request(**changes):
    data = dict(symbol='AAPL', quantity=6, take_profit_price=110, stop_loss_price=90)
    data.update(changes)
    return PositionExitOcaRequest(**data)


def service_for(*, position=10, pending_sells=2, scenario='normal'):
    service = TradingService(Settings(env='test'))
    client = SimpleNamespace(_session_generation=1, connected=True)
    client.is_connected = lambda: client.connected
    async def accounts(): return ['DU123']
    client.managed_accounts = accounts
    service._client = client
    calls = []
    async def exposure(**kwargs):
        calls.append('exposure')
        changed = scenario == 'position_change' and calls.count('exposure') > 1
        return SymbolExposureResponse(symbol='AAPL', con_id=-1 if scenario == 'invalid_contract' else 123, exchange='SMART', currency='USD',
            current_position=position + int(changed), average_cost=None, open_buy_quantity=0,
            open_sell_quantity=pending_sells, open_order_count=int(bool(pending_sells)),
            net_open_order_quantity=-pending_sells, has_position=True, has_open_orders=bool(pending_sells),
            directional_exposure='long')
    async def guard(req, *, expected_account):
        calls.append(req.order_type)
        assert expected_account == 'DU123'
        if scenario == 'session_change' and req.order_type == 'STP':
            client._session_generation += 1
        return ExecutionGuardrailsResponse(symbol='AAPL', con_id=999 if scenario == 'different_contract' else 123,
            account='DU999' if scenario == 'different_account' else 'DU123', action='SELL', quantity=req.quantity,
            order_type='MKT' if scenario == 'different_order' else req.order_type, time_in_force='DAY', allowed=True, policy_decision='allowed',
            approval_required=False, severity='ok')
    service.get_symbol_exposure = exposure
    service.get_execution_guardrails = guard
    return service, calls


async def test_preview_models_independent_fills_and_never_authorizes():
    service, calls = service_for()
    result = await service.preview_position_exit_oca(request())
    assert calls == ['exposure', 'LMT', 'STP', 'exposure']
    assert result.both_legs_and_observed_sells_position == -4
    assert result.potential_short_quantity == 4
    assert not result.pair_approval_verified and not result.authorizes_execution
    assert 'not atomic' in result.notice and 'submission remains blocked' in result.notice


async def test_both_fills_can_remain_long_without_becoming_authorization():
    service, _ = service_for(position=20, pending_sells=1)
    result = await service.preview_position_exit_oca(request(quantity=3))
    assert result.both_legs_and_observed_sells_position == 13
    assert result.potential_short_quantity == 0 and not result.authorizes_execution


@pytest.mark.parametrize('scenario', ['session_change', 'different_contract', 'different_account', 'different_order', 'position_change'])
async def test_preview_rejects_changed_or_mismatched_observation(scenario):
    service, _ = service_for(scenario=scenario)
    with pytest.raises(TradingValidationError, match='changed|do not match'):
        await service.preview_position_exit_oca(request())


@pytest.mark.parametrize('position,pending', [(0, 0), (-1, 0), (10, -1), (float('nan'), 0)])
async def test_preview_rejects_invalid_position_evidence(position, pending):
    service, _ = service_for(position=position, pending_sells=pending)
    with pytest.raises(TradingValidationError):
        await service.preview_position_exit_oca(request())


async def test_preview_rejects_invalid_price_order_and_overflow():
    service, _ = service_for()
    with pytest.raises(TradingValidationError, match='take_profit_price'):
        await service.preview_position_exit_oca(request(take_profit_price=80))
    with pytest.raises(TradingValidationError, match='supported range'):
        await service.preview_position_exit_oca(request(quantity=1e308))


def test_http_preview_requires_preview_scope_and_cannot_authorize():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings

    service, _ = service_for()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(env='test', auth_enabled=True,
        auth_agent_token='agent-test-token', auth_execute_token='execution-test-token')
    body = request().model_dump(mode='json')
    with TestClient(app) as http:
        assert http.post('/trading/positions/exit/oca/preview', json=body).status_code == 401
        response = http.post('/trading/positions/exit/oca/preview', json=body,
                             headers={'Authorization': 'Bearer agent-test-token'})
        assert response.status_code == 200
        assert response.json()['authorizes_execution'] is False
        assert response.json()['potential_short_quantity'] == 4


async def test_preview_rejects_nonpositive_contract_id():
    service, _ = service_for(scenario='invalid_contract')
    with pytest.raises(TradingValidationError, match='positive qualified contract ID'):
        await service.preview_position_exit_oca(request())
