from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import HistoricalBarResponse, HistoricalBarsResponse, InstrumentContractSpec
from app.services.trading import TradingService


def raw_bar(**changes):
    values = {'date': '2026-12-07T10:00:00+00:00', 'open': 10, 'high': 12,
              'low': 9, 'close': 11, 'volume': 100, 'average': 10.5, 'barCount': 5}
    return SimpleNamespace(**(values | changes))


@pytest.mark.parametrize('change', [
    {'open': None}, {'high': float('nan')}, {'low': float('inf')},
    {'date': None}, {'high': 8}, {'low': 13}, {'open': True},
])
def test_invalid_historical_ohlc_or_timestamp_is_rejected(change):
    with pytest.raises(TradingValidationError, match='historical bar'):
        TradingService._normalize_historical_bar(raw_bar(**change))


def test_signed_bars_are_preserved_and_missing_volume_is_unknown():
    result = TradingService._normalize_historical_bar(raw_bar(open=-5, high=-1, low=-8, close=-2, volume=-1))
    assert (result.open, result.high, result.low, result.close) == (-5, -1, -8, -2)
    assert result.volume is None


def bar(time, *, high=12, low=9, close=11, average=10.5, volume=100):
    return HistoricalBarResponse(time=time, open=10, high=high, low=low, close=close,
                                 average=average, volume=volume)


@pytest.mark.asyncio
async def test_level_map_reports_range_not_unverified_session_or_vwap():
    service = TradingService(Settings(env='test'))
    async def connected(): pass
    service._client = SimpleNamespace(ensure_connected=connected, is_connected=lambda: True, _session_generation=1)
    intraday = [bar('2026-12-07T10:00:00+00:00', average=10, volume=100),
                bar('2026-12-07T10:05:00+00:00', average=12, volume=300)]
    daily = [bar('2026-12-04'), bar('2026-12-07')]
    async def history(spec, *, timeframe, duration, what_to_show, use_rth):
        bars = daily if timeframe == '1 day' else intraday
        return HistoricalBarsResponse(symbol=spec.symbol, exchange=spec.exchange, currency=spec.currency,
            timeframe=timeframe, duration=duration, what_to_show=what_to_show, use_rth=use_rth,
            bar_count=len(bars), bars=bars)
    service.get_historical_bars = history
    result = await service.get_level_map(InstrumentContractSpec(symbol='ABC'))
    assert result.range_volume_weighted_average == pytest.approx(11.5)
    assert result.range_first_open == 10 and result.last_historical_bar_close == 11
    assert result.previous_daily_bar_close == 11 and result.last_five_daily_bars_high == 12
    assert result.intraday_vwap is None and result.session_open is None and result.prior_close is None
    assert result.current_price is None and 'not a verified complete' in result.notice
    midpoint = await service.get_level_map(InstrumentContractSpec(symbol='ABC'), what_to_show='MIDPOINT')
    assert midpoint.range_volume_weighted_average is None
    intraday.reverse()
    unordered = await service.get_level_map(InstrumentContractSpec(symbol='ABC'), intraday_duration='2 D')
    assert unordered.range_first_open is None and unordered.last_historical_bar_close is None
    assert unordered.range_high == 12


def test_range_weighted_average_requires_complete_bar_averages_and_volumes():
    good = bar('2026-12-07', average=10, volume=1)
    assert TradingService._volume_weighted_average_price([good]) == 10
    assert TradingService._volume_weighted_average_price([good, bar('2026-12-08', average=None)]) is None
    assert TradingService._volume_weighted_average_price([good, bar('2026-12-08', volume=None)]) is None
    assert TradingService._volume_weighted_average_price([bar('2026-12-07', volume=0)]) is None


def test_order_checks_reject_duplicate_or_unparseable_times():
    a = bar('2026-12-07')
    assert TradingService._historical_bars_ordered([a, bar('2026-12-08')])
    assert not TradingService._historical_bars_ordered([a, a])
    assert not TradingService._historical_bars_ordered([a, bar('unknown')])
