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


def test_market_rule_http_route_requires_read_scope_and_returns_observation():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings
    from app.models.trading import MarketRuleResponse

    settings = Settings(env='test', auth_enabled=True, auth_agent_token='read-token', auth_execute_token='execute-token')
    class Service:
        async def get_market_rule(self, rule_id):
            return MarketRuleResponse(market_rule_id=rule_id, available=False, increments=[],
                                      observed_at=datetime.now(UTC), from_cache=False)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_trading_service] = lambda: Service()
    with TestClient(app) as http:
        assert http.get('/trading/contracts/market-rules/26').status_code == 401
        response = http.get('/trading/contracts/market-rules/26', headers={'Authorization': 'Bearer read-token'})
        assert response.status_code == 200 and response.json()['market_rule_id'] == 26
        assert not response.json()['available']
        assert http.get('/trading/contracts/market-rules/true', headers={'Authorization': 'Bearer read-token'}).status_code == 422
