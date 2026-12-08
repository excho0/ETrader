from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def position(symbol):
    return SimpleNamespace(position=1, instrument_type='stock', symbol=symbol,
                           exchange='SMART', primary_exchange='NASDAQ', currency='USD',
                           account='DU123', con_id={'ABC': 123, 'XYZ': 456}[symbol])


async def paper_binding(): return (1, 'DU123')


@pytest.mark.asyncio
async def test_position_response_preserves_broker_contract_identity():
    from ib_async import Contract, Position
    service = TradingService(Settings(env='test'))
    contract = Contract(conId=123, secType='STK', symbol='ABC', exchange='SMART',
                        primaryExchange='NASDAQ', currency='USD')
    async def positions(): return [Position(account='DU123', contract=contract, position=1, avgCost=10)]
    async def connected(): pass
    service._client = SimpleNamespace(positions=positions, ensure_connected=connected,
                                      is_connected=lambda: True, _session_generation=1)
    service._record_position_snapshot = lambda *args, **kwargs: None
    result = await service.get_positions()
    assert result[0].con_id == 123 and result[0].primary_exchange == 'NASDAQ'


@pytest.mark.asyncio
async def test_flatten_audit_reports_submitted_requests_not_completed_positions():
    service = TradingService(Settings(env='test'))
    async def positions(): return [position('ABC')]
    async def close(request, **identity):
        assert identity == {'expected_contract_id': 123, 'expected_account': 'DU123'}
        assert request.primary_exchange == 'NASDAQ'
        return SimpleNamespace(order_id='1')
    audits = []
    async def audit(*args): audits.append(args)
    service.get_positions = positions
    service._capture_paper_order_binding = paper_binding
    service.close_symbol_position = close
    service._write_audit_event = audit
    result = await service.flatten_all_positions()
    assert len(result) == 1 and audits[0][0] == 'position_close_requests_submitted'


@pytest.mark.asyncio
async def test_flatten_partial_failure_warns_close_orders_may_have_been_submitted():
    service = TradingService(Settings(env='test'))
    async def positions(): return [position('ABC'), position('XYZ')]
    submitted = []
    async def close(request, **identity):
        if submitted:
            raise TradingValidationError('second request failed')
        submitted.append(request.symbol)
        return SimpleNamespace(order_id='1')
    service.get_positions = positions
    service._capture_paper_order_binding = paper_binding
    service.close_symbol_position = close
    with pytest.raises(TradingValidationError, match='close requests may have been submitted'):
        await service.flatten_all_positions()
    assert submitted == ['ABC']


@pytest.mark.asyncio
async def test_flatten_audit_failure_warns_close_orders_may_have_been_submitted():
    service = TradingService(Settings(env='test'))
    async def positions(): return [position('ABC')]
    async def close(_, **identity): return SimpleNamespace(order_id='1')
    async def audit(*args): raise RuntimeError('database unavailable')
    service.get_positions = positions
    service._capture_paper_order_binding = paper_binding
    service.close_symbol_position = close
    service._write_audit_event = audit
    with pytest.raises(TradingValidationError, match='audit failed; close requests may have been submitted'):
        await service.flatten_all_positions()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['missing', 'duplicate', 'foreign', 'nonfinite', 'blank_account'])
async def test_flatten_rejects_invalid_batch_before_any_submission(case):
    service = TradingService(Settings(env='test'))
    first, second = position('ABC'), position('XYZ')
    if case == 'missing':
        second.con_id = None
    if case == 'duplicate':
        second.con_id = first.con_id
    if case == 'foreign':
        second.account = 'DU999'
    if case == 'nonfinite':
        second.position = float('nan')
    if case == 'blank_account':
        second.account = '   '
    async def positions(): return [first, second]
    sent = []
    async def close(*args, **kwargs): sent.append(True)
    service.get_positions = positions
    service._capture_paper_order_binding = paper_binding
    service.close_symbol_position = close
    with pytest.raises(TradingValidationError, match='Cannot flatten'):
        await service.flatten_all_positions()
    assert not sent


@pytest.mark.asyncio
async def test_close_rejects_requalified_contract_or_account_before_quote():
    from app.models.trading import ClosePositionRequest
    service = TradingService(Settings(env='test'))
    service._capture_paper_order_binding = paper_binding
    async def exposure(**kwargs): return SimpleNamespace(con_id=456)
    service.get_symbol_exposure = exposure
    request = ClosePositionRequest(symbol='ABC', client_request_id='test')
    with pytest.raises(TradingValidationError, match='account differs'):
        await service._close_symbol_position_locked(request, expected_contract_id=123, expected_account='DU999')
    with pytest.raises(TradingValidationError, match='contract differs'):
        await service._close_symbol_position_locked(request, expected_contract_id=123, expected_account='DU123')


@pytest.fixture(autouse=True)
def isolate_other_controls_from_temporary_account_gate(monkeypatch):
    """Exercise existing controls independently; the real gate has dedicated tests."""
    from app.services.risk import account_value_execution_gate
    monkeypatch.setattr(account_value_execution_gate, "require_verified_account_values", lambda: None)
