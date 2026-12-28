from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import AccountRiskSnapshotResponse, ExecutionGuardrailsResponse, PositionExitOcaRequest, SymbolExposureResponse
from app.services.trading import TradingService


def request(**changes):
    data = dict(symbol='AAPL', quantity=6, take_profit_price=110, stop_loss_price=90)
    data.update(changes)
    return PositionExitOcaRequest(**data)


def service_for(*, position=10, pending_sells=2, scenario='normal'):
    service = TradingService(Settings(env='test'))
    client = SimpleNamespace(_session_generation=1, connected=True, connected_mode='paper')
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
            highest_known_open_order_price=(200 if scenario == 'high_pending' else 100) if pending_sells and scenario != 'unpriced' else None,
            open_orders_without_known_price=1 if scenario == 'unpriced' else 0,
            unmodeled_position_count=1 if scenario == 'unmodeled' else 0,
            other_open_order_count=1 if scenario in {'other_unpriced', 'other_valued', 'other_currency_mismatch', 'other_zero'} else 0,
            other_open_orders_unvalued=1 if scenario == 'other_unpriced' else 0,
            other_open_order_base_currency=('EUR' if scenario == 'other_currency_mismatch' else 'USD') if scenario in {'other_valued', 'other_currency_mismatch', 'other_zero'} else None,
            other_open_order_estimated_base_notional=200 if scenario in {'other_valued', 'other_currency_mismatch'} else 0,
            net_open_order_quantity=-pending_sells, has_position=True, has_open_orders=bool(pending_sells),
            directional_exposure='long')
    async def guard(req, *, expected_account):
        calls.append(req.order_type)
        assert expected_account == 'DU123'
        if scenario == 'session_change' and req.order_type == 'STP':
            client._session_generation += 1
        if scenario == 'mode_change' and req.order_type == 'STP':
            client.connected_mode = 'live'
        return ExecutionGuardrailsResponse(symbol='AAPL', con_id=999 if scenario == 'different_contract' else 123,
            account='DU999' if scenario == 'different_account' else 'DU123', action='SELL', quantity=req.quantity,
            order_type='MKT' if scenario == 'different_order' else req.order_type, time_in_force='DAY', allowed=True, policy_decision='allowed',
            approval_required=False, severity='ok', base_currency='EUR' if scenario == 'currency_mismatch' and req.order_type == 'STP' else 'USD',
            estimated_notional_base=None if scenario == 'missing_notional' else req.quantity * (110 if req.order_type == 'LMT' else 100),
            exchange_rate_to_base=1)
    async def account_risk():
        calls.append('account_risk')
        return AccountRiskSnapshotResponse(account='DU999' if scenario == 'risk_account_mismatch' else 'DU123',
            base_currency='EUR' if scenario == 'risk_currency_mismatch' else 'USD',
            summary_source='unavailable' if scenario == 'risk_source_missing' else 'request_scoped',
            summary_observed_at=None if scenario == 'risk_source_missing' else datetime.now(UTC) + timedelta(
                seconds=-31 if scenario == 'stale_observation' else 60 if scenario == 'future_observation' else 0),
            net_liquidation=None if scenario == 'net_missing' else 1_000_000,
            gross_position_value=None if scenario == 'gross_missing' else 0,
            position_count=1, open_order_count=0, connected_mode='paper', max_order_quantity=1000,
            paper_order_submission_enabled=False)
    service.get_symbol_exposure = exposure
    service.get_execution_guardrails = guard
    service.get_account_risk_snapshot = account_risk
    return service, calls


async def test_preview_models_independent_fills_and_never_authorizes():
    service, calls = service_for()
    result = await service.preview_position_exit_oca(request())
    assert calls == ['exposure', 'LMT', 'STP', 'account_risk', 'exposure']
    assert result.both_legs_and_observed_sells_position == -4
    assert result.potential_short_quantity == 4
    assert not result.pair_approval_verified and not result.authorizes_execution
    assert 'not atomic' in result.notice and 'submission remains blocked' in result.notice


async def test_both_fills_can_remain_long_without_becoming_authorization():
    service, _ = service_for(position=20, pending_sells=1)
    result = await service.preview_position_exit_oca(request(quantity=3))
    assert result.both_legs_and_observed_sells_position == 13
    assert result.potential_short_quantity == 0 and not result.authorizes_execution


@pytest.mark.parametrize('scenario', ['session_change', 'mode_change', 'different_contract', 'different_account', 'different_order', 'position_change'])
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


async def test_pair_combines_notional_and_detects_order_count_and_short_risk():
    service, _ = service_for()
    service._settings.risk_max_trade_notional = 1000
    service._settings.risk_paper_approval_trade_notional = 1200
    service._settings.risk_max_open_orders_per_symbol = 2
    result = await service.preview_position_exit_oca(request())
    assert result.combined_estimated_notional_base == 1320
    assert result.estimate_base_currency == 'USD' and result.pair_approval_may_be_required is True
    assert any('notional limit' in item for item in result.partial_pair_policy_blockers)
    assert any('order count' in item for item in result.partial_pair_policy_blockers)
    assert any('short position' in item for item in result.partial_pair_policy_blockers)
    assert result.pair_approval_verified is False and result.authorizes_execution is False


@pytest.mark.parametrize('scenario', ['currency_mismatch', 'missing_notional'])
async def test_pair_does_not_guess_notional_or_approval_when_input_is_ambiguous(scenario):
    service, _ = service_for(position=20, pending_sells=0, scenario=scenario)
    result = await service.preview_position_exit_oca(request())
    assert result.combined_estimated_notional_base is None and result.estimate_base_currency is None
    assert result.pair_approval_may_be_required is None
    assert any('unavailable or has inconsistent' in item for item in result.partial_pair_policy_blockers)
    assert result.authorizes_execution is False


async def test_pair_can_be_below_partial_thresholds_without_authorization():
    service, _ = service_for(position=20, pending_sells=0)
    result = await service.preview_position_exit_oca(request(quantity=3))
    assert result.combined_estimated_notional_base == 660
    assert result.pair_approval_may_be_required is False and result.partial_pair_policy_blockers == []
    assert result.authorizes_execution is False


def test_pair_policy_rejects_nonfinite_estimate_and_preserves_known_approval():
    from app.services.oca_pair_policy import estimate_pair_policy
    service, _ = service_for()
    profile = service._policy_profile()
    leg = ExecutionGuardrailsResponse(symbol='AAPL', action='SELL', quantity=1, order_type='LMT',
        time_in_force='DAY', allowed=True, policy_decision='allowed_with_approval', approval_required=True,
        severity='warning', base_currency='USD', estimated_notional_base=float('inf'))
    result = estimate_pair_policy(take_profit=leg, stop_loss=leg, open_order_count=0,
                                  position_if_both=Decimal(1), profile=profile)
    assert result.combined_notional is None and result.approval_may_be_required is True
    assert any('unavailable' in item for item in result.blockers)


def test_pair_approval_and_authorization_cannot_be_constructed_as_true():
    from datetime import UTC, datetime
    from pydantic import ValidationError
    from app.models.trading import OcaPairRiskPreviewResponse
    leg = ExecutionGuardrailsResponse(symbol='AAPL', action='SELL', quantity=1, order_type='LMT',
        time_in_force='DAY', allowed=True, policy_decision='allowed', approval_required=False, severity='ok')
    fields = dict(account='DU123', con_id=1, observed_position=10, observed_open_sell_quantity=0,
                  quantity_per_leg=1, both_legs_and_observed_sells_position=8, potential_short_quantity=0,
                  take_profit_guardrails=leg, stop_loss_guardrails=leg, observed_at=datetime.now(UTC))
    for key in ('authorizes_execution', 'pair_approval_verified'):
        with pytest.raises(ValidationError):
            OcaPairRiskPreviewResponse(**fields, **{key: True})


def test_pair_policy_propagates_blocked_leg():
    from app.services.oca_pair_policy import estimate_pair_policy
    service, _ = service_for()
    leg = ExecutionGuardrailsResponse(symbol='AAPL', action='SELL', quantity=1, order_type='LMT',
        time_in_force='DAY', allowed=False, policy_decision='blocked', approval_required=False,
        severity='error', base_currency='USD', estimated_notional_base=100)
    result = estimate_pair_policy(take_profit=leg, stop_loss=leg, open_order_count=0,
                                  position_if_both=Decimal(1), profile=service._policy_profile())
    assert any('individual leg is blocked' in item for item in result.blockers)


async def test_pair_position_concentration_and_gross_proxy_compare_limits():
    service, _ = service_for()
    service._settings.risk_max_position_notional = 1000
    service._settings.risk_max_symbol_concentration_pct = .1
    service._settings.risk_max_daily_new_exposure = 1500
    result = await service.preview_position_exit_oca(request())
    assert result.combined_estimated_position_base == 1100
    assert result.estimated_pair_concentration_percent == pytest.approx(.11)
    assert result.estimated_pair_gross_proxy_base == 1540
    assert any('position notional limit' in item for item in result.partial_pair_policy_blockers)
    assert any('concentration limit' in item for item in result.partial_pair_policy_blockers)
    assert any('gross proxy limit' in item for item in result.partial_pair_policy_blockers)
    assert result.authorizes_execution is False


@pytest.mark.parametrize('scenario', ['unpriced', 'risk_currency_mismatch', 'risk_source_missing'])
async def test_pair_missing_price_or_identity_never_becomes_zero_exposure(scenario):
    service, _ = service_for(scenario=scenario)
    result = await service.preview_position_exit_oca(request())
    assert result.combined_estimated_position_base is None
    assert result.estimated_pair_concentration_percent is None and result.estimated_pair_gross_proxy_base is None
    assert result.partial_pair_policy_blockers and not result.authorizes_execution


@pytest.mark.parametrize('scenario', ['gross_missing', 'unmodeled', 'other_unpriced'])
async def test_pair_unmodeled_or_missing_gross_does_not_produce_gross_proxy(scenario):
    service, _ = service_for(scenario=scenario)
    result = await service.preview_position_exit_oca(request())
    assert result.combined_estimated_position_base == 1100
    assert result.estimated_pair_gross_proxy_base is None
    assert any('gross exposure proxy is unavailable' in item for item in result.partial_pair_policy_blockers)


async def test_pair_missing_net_liquidation_does_not_guess_concentration():
    service, _ = service_for(scenario='net_missing')
    result = await service.preview_position_exit_oca(request())
    assert result.combined_estimated_position_base == 1100 and result.estimated_pair_concentration_percent is None
    assert any('net liquidation' in item for item in result.partial_pair_policy_blockers)


async def test_pair_rejects_other_account_risk_snapshot():
    service, _ = service_for(scenario='risk_account_mismatch')
    with pytest.raises(TradingValidationError, match='account-risk observation does not match'):
        await service.preview_position_exit_oca(request())


async def test_higher_pending_price_increases_pair_position_and_gross_estimates():
    service, _ = service_for(scenario='high_pending')
    result = await service.preview_position_exit_oca(request())
    assert result.combined_estimated_position_base == 2000
    assert result.estimated_pair_gross_proxy_base == 1720


async def test_other_contract_pending_orders_are_included_only_with_matching_currency():
    service, _ = service_for(scenario='other_valued')
    result = await service.preview_position_exit_oca(request())
    assert result.estimated_pair_gross_proxy_base == 1740
    service, _ = service_for(scenario='other_currency_mismatch')
    result = await service.preview_position_exit_oca(request())
    assert result.estimated_pair_gross_proxy_base is None
    assert any('gross exposure proxy is unavailable' in item for item in result.partial_pair_policy_blockers)


async def test_other_order_without_positive_valuation_does_not_create_gross_proxy():
    service, _ = service_for(scenario='other_zero')
    result = await service.preview_position_exit_oca(request())
    assert result.estimated_pair_gross_proxy_base is None
    assert any('gross exposure proxy is unavailable' in item for item in result.partial_pair_policy_blockers)


@pytest.mark.parametrize('scenario', ['stale_observation', 'future_observation'])
async def test_local_account_observation_age_blocks_pair_exposure_estimates(scenario):
    service, _ = service_for(scenario=scenario)
    result = await service.preview_position_exit_oca(request())
    assert result.combined_estimated_position_base is None and result.estimated_pair_gross_proxy_base is None
    assert any('stale or in the future' in item for item in result.partial_pair_policy_blockers)
    assert result.authorizes_execution is False


@pytest.mark.parametrize('age', [0, -1, 301, float('inf'), float('nan')])
def test_account_observation_age_configuration_is_bounded(age):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        Settings(env='test', risk_account_observation_max_age_seconds=age)


@pytest.mark.parametrize('field,value', [
    ('max_observation_age_seconds', float('nan')),
    ('max_observation_age_seconds', float('inf')),
    ('max_observation_age_seconds', 0),
    ('quantity', 0),
    ('quantity', float('nan')),
    ('quantity', True),
    ('position_if_both', Decimal('NaN')),
    ('current_position', float('inf')),
])
async def test_pair_exposure_rejects_invalid_numeric_evidence(field, value):
    from app.services.oca_pair_policy import estimate_pair_exposure

    service, _ = service_for()
    preview = await service.preview_position_exit_oca(request())
    exposure = await service.get_symbol_exposure()
    risk = await service.get_account_risk_snapshot()
    values = dict(take_profit=preview.take_profit_guardrails, stop_loss=preview.stop_loss_guardrails,
        pair=SimpleNamespace(base_currency='USD', combined_notional=1320),
        exposure=exposure, account_risk=risk, quantity=6, position_if_both=Decimal(-4),
        profile=service._policy_profile(), max_observation_age_seconds=30)
    if field == 'current_position':
        values['exposure'] = exposure.model_copy(update={'current_position': value})
    else:
        values[field] = value
    result = estimate_pair_exposure(**values)
    assert result.position_base is None
    assert result.gross_proxy_base is None
    assert result.blockers == ['Pair exposure inputs are invalid']
