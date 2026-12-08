from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from ib_async import Contract, ContractDetails

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def evaluate(hours, timezone, iso):
    return TradingService._evaluate_broker_hours(hours, timezone, datetime.fromisoformat(iso))


def test_holiday_early_close_and_half_open_boundary():
    hours = '20261224:0930-1300;20261225:CLOSED;20261226:CLOSED'
    assert evaluate(hours, 'America/New_York', '2026-12-25T16:00:00+00:00') is False
    hours = '20261126:CLOSED;20261127:0930-1300;20261128:CLOSED'
    assert evaluate(hours, 'America/New_York', '2026-11-27T17:59:00+00:00') is True
    assert evaluate(hours, 'America/New_York', '2026-11-27T18:00:00+00:00') is False


def test_missing_coverage_invalid_timezone_and_ambiguous_time_are_unknown():
    assert evaluate('20261225:CLOSED', 'America/New_York', '2026-12-25T16:00:00+00:00') is None
    assert evaluate('20261224:CLOSED;20261225:CLOSED', 'UTC', '2026-12-25T16:00:00+00:00') is None
    assert evaluate('20261224:CLOSED;20261225:CLOSED', 'Not/AZone', '2026-12-25T16:00:00+00:00') is None
    assert evaluate('20261224:CLOSED;20261225:CLOSED', 'EST', '2026-12-25T16:00:00+00:00') is None
    assert evaluate('20260307:CLOSED;20260308:0230-0400', 'America/New_York', '2026-03-08T08:00:00+00:00') is None
    assert evaluate('20261101:0130-0230', 'America/New_York', '2026-11-01T07:00:00+00:00') is None
    assert evaluate('20261224:CLOSED;20261225:bad', 'UTC', '2026-12-25T16:00:00+00:00') is None
    assert evaluate('20261224:CLOSED;20261225:2026:1225:0930-1600', 'UTC', '2026-12-25T16:00:00+00:00') is None


def test_overnight_explicit_dates_are_respected():
    hours = '20261224:20261224:2200-20261225:0200;20261225:CLOSED;20261226:CLOSED'
    assert evaluate(hours, 'UTC', '2026-12-25T01:30:00+00:00') is True
    assert evaluate(hours, 'UTC', '2026-12-25T02:00:00+00:00') is False
    assert evaluate('20261224:2200-0200;20261225:CLOSED', 'UTC', '2026-12-25T01:00:00+00:00') is None


@pytest.mark.asyncio
async def test_unspecified_session_is_unknown_and_never_approves_orders():
    service = TradingService(Settings(env='test'))
    result = await service.get_market_session_status()
    assert result.session == 'unknown' and result.is_open is None
    assert result.allows_market_orders is None and result.allows_limit_orders is None
    with pytest.raises(TradingValidationError):
        await service.get_market_session_status(con_id=123)


@pytest.mark.asyncio
async def test_contract_schedule_requires_unique_identity_and_stable_session():
    now = datetime.now(UTC)
    today, yesterday, tomorrow = (now + timedelta(days=n) for n in (0,-1,1))
    day, prev, next_day = (value.strftime('%Y%m%d') for value in (today,yesterday,tomorrow))
    hours = f'{prev}:CLOSED;{day}:{day}:0000-{next_day}:0000'
    detail = ContractDetails(contract=Contract(conId=123, secType='STK'), timeZoneId='UTC',
                             tradingHours=hours, liquidHours=hours)
    async def connected(): pass
    async def discover(query): return [detail]
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(ensure_connected=connected, discover_contracts=discover,
                                      is_connected=lambda:True, _session_generation=1)
    result = await service.get_market_session_status(con_id=123, exchange='smart')
    assert result.is_open and result.liquid_open and result.session == 'liquid'
    assert result.source == 'broker_schedule' and result.allows_market_orders is None
    async def ambiguous(query): return [detail, detail]
    service._client.discover_contracts = ambiguous
    with pytest.raises(TradingValidationError, match='unique'):
        await service.get_market_session_status(con_id=123, exchange='SMART')
    async def reconnect(query):
        service._client._session_generation += 1
        return [detail]
    service._client.discover_contracts = reconnect
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_market_session_status(con_id=123, exchange='SMART')


@pytest.mark.asyncio
async def test_session_time_is_measured_after_broker_response(monkeypatch):
    class Clock(datetime):
        instants = iter([datetime(2026, 12, 25, 11, 59, 59, tzinfo=UTC),
                         datetime(2026, 12, 25, 12, 0, tzinfo=UTC)])

        @classmethod
        def now(cls, tz=None):
            return next(cls.instants)

    monkeypatch.setattr('app.services.trading.datetime', Clock)
    hours = '20261224:CLOSED;20261225:0900-1200;20261226:CLOSED'
    detail = ContractDetails(contract=Contract(conId=123, secType='STK'), timeZoneId='UTC',
                             tradingHours=hours, liquidHours=hours)
    async def connected(): pass
    async def discover(query): return [detail]
    service = TradingService(Settings(env='test'))
    service._client = SimpleNamespace(ensure_connected=connected, discover_contracts=discover,
                                      is_connected=lambda: True, _session_generation=1)
    result = await service.get_market_session_status(con_id=123, exchange='SMART')
    assert result.is_open is False and result.session == 'closed'
