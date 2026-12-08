from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


@pytest.mark.asyncio
async def test_market_rule_preserves_price_bands_and_missing_data():
    service = TradingService(Settings(env="test"))
    async def market_rule(rule_id):
        return [SimpleNamespace(lowEdge=1.0, increment=0.05), SimpleNamespace(lowEdge=0.0, increment=0.01)]
    service._client.market_rule = market_rule
    result = await service.get_market_rule(26)
    assert result.available
    assert [(item.low_edge, item.increment) for item in result.increments] == [(0, 0.01), (1, 0.05)]
    async def unavailable(rule_id): return None
    service._client.market_rule = unavailable
    assert not (await service.get_market_rule(26)).available
    with pytest.raises(TradingValidationError):
        await service.get_market_rule(0)


@pytest.mark.asyncio
async def test_market_rule_rejects_invalid_increment():
    service = TradingService(Settings(env="test"))
    async def market_rule(rule_id): return [SimpleNamespace(lowEdge=0, increment=0)]
    service._client.market_rule = market_rule
    with pytest.raises(TradingValidationError, match="invalid market rule"):
        await service.get_market_rule(26)


@pytest.mark.asyncio
async def test_market_rule_rejects_duplicate_price_bands():
    service = TradingService(Settings(env="test"))
    async def market_rule(rule_id):
        return [SimpleNamespace(lowEdge=0, increment=.01), SimpleNamespace(lowEdge=0, increment=.05)]
    service._client.market_rule = market_rule
    with pytest.raises(TradingValidationError, match="invalid market rule"):
        await service.get_market_rule(26)


@pytest.mark.asyncio
async def test_market_rule_rejects_changed_session():
    from app.services.ib_client import IBGatewayClient
    client = IBGatewayClient(Settings(env="test"))
    async def connected(): pass
    async def rule(rule_id):
        client._session_generation += 1
        return []
    client.ensure_connected = connected
    client._ib = SimpleNamespace(reqMarketRuleAsync=rule, isConnected=lambda: True)
    with pytest.raises(TradingValidationError, match="session changed"):
        await client.market_rule(26)
