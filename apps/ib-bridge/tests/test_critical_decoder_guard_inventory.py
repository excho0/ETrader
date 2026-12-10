"""Keep risk-sensitive IB decoder messages assigned to fail-closed guards.

The message IDs are part of the pinned ib_async wire decoder. Existing tests
exercise each guard's failure behavior; this inventory prevents an upgrade or
refactor from silently dropping a critical callback from those guards.
"""

from app.services.risk_execution_cache_guard import RiskExecutionCacheDecoderGuard
from app.services.risk_market_data_decoder_guard import RiskMarketDataDecoderGuard
from app.services.risk_open_order_cache_guard import RiskOpenOrderCacheDecoderGuard
from app.services.risk_pnl_cache_guard import RiskPnLCacheDecoderGuard
from app.services.risk_position_cache_guard import RiskPositionCacheDecoderGuard
from app.services.startup_sync_guard import _STARTUP_DECODER_CALLBACKS


def test_startup_sync_guards_identity_and_risk_cache_callbacks():
    assert set(_STARTUP_DECODER_CALLBACKS) == {5, 6, 7, 15, 61, 73, 101}


def test_session_risk_cache_guards_cover_critical_callbacks():
    assert set(RiskExecutionCacheDecoderGuard._MESSAGE_IDS) == {11, 59}
    assert set(RiskMarketDataDecoderGuard._MESSAGE_IDS) == {1, 2, 17, 21, 86, 87, 99}
    assert set(RiskOpenOrderCacheDecoderGuard._MESSAGE_IDS) == {5}
    assert set(RiskOpenOrderCacheDecoderGuard._LOGGED_MESSAGE_IDS) == {3}
    assert set(RiskPnLCacheDecoderGuard._MESSAGE_IDS) == {94, 95}
    assert set(RiskPositionCacheDecoderGuard._MESSAGE_IDS) == {7, 61}
