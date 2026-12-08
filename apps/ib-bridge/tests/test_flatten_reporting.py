from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def position(symbol):
    return SimpleNamespace(position=1, instrument_type='stock', symbol=symbol,
                           exchange='SMART', currency='USD')


@pytest.mark.asyncio
async def test_flatten_audit_reports_submitted_requests_not_completed_positions():
    service = TradingService(Settings(env='test'))
    async def positions(): return [position('ABC')]
    async def close(_): return SimpleNamespace(order_id='1')
    audits = []
    async def audit(*args): audits.append(args)
    service.get_positions = positions
    service.close_symbol_position = close
    service._write_audit_event = audit
    result = await service.flatten_all_positions()
    assert len(result) == 1 and audits[0][0] == 'position_close_requests_submitted'


@pytest.mark.asyncio
async def test_flatten_partial_failure_warns_close_orders_may_have_been_submitted():
    service = TradingService(Settings(env='test'))
    async def positions(): return [position('ABC'), position('XYZ')]
    submitted = []
    async def close(request):
        if submitted:
            raise TradingValidationError('second request failed')
        submitted.append(request.symbol)
        return SimpleNamespace(order_id='1')
    service.get_positions = positions
    service.close_symbol_position = close
    with pytest.raises(TradingValidationError, match='close requests may have been submitted'):
        await service.flatten_all_positions()
    assert submitted == ['ABC']


@pytest.mark.asyncio
async def test_flatten_audit_failure_warns_close_orders_may_have_been_submitted():
    service = TradingService(Settings(env='test'))
    async def positions(): return [position('ABC')]
    async def close(_): return SimpleNamespace(order_id='1')
    async def audit(*args): raise RuntimeError('database unavailable')
    service.get_positions = positions
    service.close_symbol_position = close
    service._write_audit_event = audit
    with pytest.raises(TradingValidationError, match='audit failed; close requests may have been submitted'):
        await service.flatten_all_positions()
