from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app import mcp_server
from app.api.routes import trading as http
from app.core.instrument_types import InstrumentType


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['quote', 'instrument_quote', 'market_snapshot', 'instrument_market_snapshot'])
async def test_http_quote_and_snapshot_use_full_service_deadline(monkeypatch, entry):
    async def result(*args, **kwargs): return 'ok'
    service = SimpleNamespace(quote_total_timeout_seconds=42, get_stock_quote=result, get_market_quote=result,
                              get_market_snapshot=result, get_instrument_snapshot=result)
    deadlines = []
    async def wait(coro, *, seconds):
        deadlines.append(seconds)
        return await coro
    monkeypatch.setattr(http, '_with_market_data_timeout', wait)
    args = dict(symbol='AAPL', primary_exchange=None, currency='USD', exchange='SMART', trading_service=service, _=None)
    if entry.startswith('instrument_'):
        args['instrument_type'] = InstrumentType.STOCK
    assert await getattr(http, entry)(**args) == 'ok'
    assert deadlines == [42]


@pytest.mark.asyncio
@pytest.mark.parametrize('entry', ['market_quote', 'stock_quote', 'instrument_snapshot', 'market_snapshot'])
async def test_mcp_quote_and_snapshot_use_full_service_deadline(monkeypatch, entry):
    async def result(*args, **kwargs): return 'ok'
    service = SimpleNamespace(quote_total_timeout_seconds=42, get_stock_quote=result, get_market_quote=result,
                              get_market_snapshot=result, get_instrument_snapshot=result)
    @asynccontextmanager
    async def current_service():
        yield service
    deadlines = []
    async def wait(coro, *, seconds):
        deadlines.append(seconds)
        return await coro
    monkeypatch.setattr(mcp_server, 'require_mcp_scopes', lambda *_: None)
    monkeypatch.setattr(mcp_server, 'current_trading_service', current_service)
    monkeypatch.setattr(mcp_server, '_with_market_data_timeout', wait)
    assert await getattr(mcp_server, entry)(symbol='AAPL') == 'ok'
    assert deadlines == [42]
