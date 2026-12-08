from contextlib import asynccontextmanager
from types import SimpleNamespace

import asyncio

import pytest

from app import mcp_server
from app.api.routes import trading as http
from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.core.instrument_types import InstrumentType
from app.models.trading import HistoricalBarResponse, HistoricalBarsResponse, InstrumentContractSpec
from app.services.trading import TradingService


def client():
    state = SimpleNamespace(_session_generation=1, connected=True, calls=0, change=False)
    async def ensure(): pass
    async def history(*args, **kwargs):
        state.calls += 1
        if state.change:
            state._session_generation += 1
        value = state._session_generation
        return [SimpleNamespace(date='2026-12-07', open=value, high=value, low=value, close=value)]
    state.ensure_connected = ensure
    state.is_connected = lambda: state.connected
    state.historical_bars = history
    return state


@pytest.mark.asyncio
async def test_history_cache_does_not_cross_session_and_rejects_midrequest_reconnect():
    service = TradingService(Settings(env='test'))
    service._client = broker = client()
    spec = InstrumentContractSpec(symbol='ABC')
    async def history(): return await service.get_historical_bars(spec, timeframe='1 day', duration='5 D')
    assert (await history()).bars[0].close == 1
    assert (await history()).bars[0].close == 1 and broker.calls == 1
    broker._session_generation = 2
    assert (await history()).bars[0].close == 2 and broker.calls == 2
    broker._session_generation = 3
    broker.change = True
    with pytest.raises(TradingValidationError, match='session changed'):
        await history()
    broker.connected = False
    with pytest.raises(TradingValidationError, match='session unavailable'):
        await history()


@pytest.mark.asyncio
async def test_historical_request_deadline_cancels_hung_broker(monkeypatch):
    service = TradingService(Settings(env='test'))
    service._client = broker = client()
    monkeypatch.setattr(TradingService, 'historical_request_timeout_seconds', property(lambda self: 0.01))
    cancelled = []
    async def hung(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    broker.historical_bars = hung
    with pytest.raises(TimeoutError):
        await service.get_historical_bars(InstrumentContractSpec(symbol='ABC'), timeframe='1 day', duration='5 D')
    assert cancelled == [True] and not service._read_cache


@pytest.mark.asyncio
@pytest.mark.parametrize('method', ['get_multi_timeframe_bars', 'get_level_map'])
async def test_composite_history_rejects_session_change_between_frames(method):
    service = TradingService(Settings(env='test'))
    service._client = broker = client()
    calls = []
    async def history(spec, *, timeframe, duration, what_to_show, use_rth):
        calls.append(timeframe)
        if len(calls) == 2:
            broker._session_generation += 1
        return HistoricalBarsResponse(symbol=spec.symbol, exchange=spec.exchange, currency=spec.currency,
            timeframe=timeframe, duration=duration, what_to_show=what_to_show, use_rth=use_rth, bar_count=1,
            bars=[HistoricalBarResponse(time='2026-12-07', open=1, high=1, low=1, close=1)])
    service.get_historical_bars = history
    with pytest.raises(TradingValidationError, match='session changed'):
        await getattr(service, method)(InstrumentContractSpec(symbol='ABC'))


@pytest.mark.asyncio
@pytest.mark.parametrize(('entry', 'count'), [('historical_bars', 1), ('multi_timeframe_bars', 4), ('level_map', 2)])
async def test_history_adapters_use_budget_for_number_of_requests(monkeypatch, entry, count):
    service = TradingService(Settings(env='test'))
    async def result(*args, **kwargs): return 'ok'
    service.get_historical_bars = service.get_multi_timeframe_bars = service.get_level_map = result
    budgets = []
    async def wait(coro, *, seconds):
        budgets.append(seconds)
        return await coro
    monkeypatch.setattr(http, '_with_market_data_timeout', wait)
    kwargs = dict(instrument_type=InstrumentType.STOCK, symbol='ABC', what_to_show='TRADES', use_rth=True,
                  primary_exchange=None, currency='USD', exchange='SMART', trading_service=service, _=None)
    if entry == 'historical_bars':
        kwargs.update(timeframe='1 day', duration='5 D')
    if entry == 'level_map':
        kwargs.update(intraday_timeframe='5 mins', intraday_duration='1 D', daily_duration='10 D')
    assert await getattr(http, entry)(**kwargs) == 'ok'
    @asynccontextmanager
    async def current(): yield service
    monkeypatch.setattr(mcp_server, 'current_trading_service', current)
    monkeypatch.setattr(mcp_server, 'require_mcp_scopes', lambda *_: None)
    monkeypatch.setattr(mcp_server, '_with_market_data_timeout', wait)
    assert await getattr(mcp_server, entry)(symbol='ABC') == 'ok'
    assert budgets == [service.historical_total_timeout_seconds(count)] * 2
