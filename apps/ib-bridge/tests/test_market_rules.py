from types import SimpleNamespace
from datetime import UTC, datetime

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


@pytest.mark.asyncio
async def test_market_rule_preserves_price_bands_and_missing_data():
    service = TradingService(Settings(env="test"))
    async def market_rule(rule_id):
        return SimpleNamespace(increments=[SimpleNamespace(lowEdge=1.0, increment=0.05),
                                           SimpleNamespace(lowEdge=0.0, increment=0.01)],
                               observed_at=datetime.now(UTC), from_cache=False)
    service._client.market_rule = market_rule
    result = await service.get_market_rule(26)
    assert result.available and result.observed_at.tzinfo is not None and not result.from_cache
    assert [(item.low_edge, item.increment) for item in result.increments] == [(0, 0.01), (1, 0.05)]
    async def unavailable(rule_id): return SimpleNamespace(increments=[], observed_at=datetime.now(UTC), from_cache=False)
    service._client.market_rule = unavailable
    assert not (await service.get_market_rule(26)).available
    with pytest.raises(TradingValidationError):
        await service.get_market_rule(0)


@pytest.mark.asyncio
async def test_market_rule_rejects_invalid_increment():
    service = TradingService(Settings(env="test"))
    async def market_rule(rule_id): return SimpleNamespace(increments=[SimpleNamespace(lowEdge=0, increment=0)], observed_at=datetime.now(UTC), from_cache=False)
    service._client.market_rule = market_rule
    with pytest.raises(TradingValidationError, match="invalid market rule"):
        await service.get_market_rule(26)


@pytest.mark.asyncio
async def test_market_rule_rejects_duplicate_price_bands():
    service = TradingService(Settings(env="test"))
    async def market_rule(rule_id):
        return SimpleNamespace(increments=[SimpleNamespace(lowEdge=0, increment=.01),
                                           SimpleNamespace(lowEdge=0, increment=.05)],
                               observed_at=datetime.now(UTC), from_cache=False)
    service._client.market_rule = market_rule
    with pytest.raises(TradingValidationError, match="invalid market rule"):
        await service.get_market_rule(26)
