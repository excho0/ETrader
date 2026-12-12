from contextlib import asynccontextmanager

import pytest

from app.core.config import Settings
from app.models.trading import (
    ComboHistoryRequest,
    ComboQuoteRequest,
    ContractComboLeg,
    ContractDiscoveryRequest,
    GenericHistoryRequest,
)
from app.services.trading import TradingService


def _queries():
    legs = [
        ContractComboLeg(con_id=101, ratio=1, action="BUY", exchange="SMART"),
        ContractComboLeg(con_id=202, ratio=1, action="SELL", exchange="SMART"),
    ]
    quote = ComboQuoteRequest(symbol="PAIR", currency="USD", exchange="SMART", legs=legs)
    history = ComboHistoryRequest.model_validate(quote.model_dump())
    generic = GenericHistoryRequest(contract=ContractDiscoveryRequest(con_id=101))
    return quote, history, generic


def _service():
    service = TradingService(Settings(
        env="test", ib_connect_timeout_seconds=2, ib_request_timeout_seconds=3,
        ib_market_data_timeout_seconds=4,
    ))
    async def result(_query):
        return object()
    service.get_combo_quote = result
    service.get_combo_leg_history = result
    service.get_combo_history = result
    service.get_generic_history = result

    async def news_result(_request, *, source):
        return object()

    async def news_read_result(**_kwargs):
        return object()

    service.get_historical_news = news_result
    service.get_news_providers = news_read_result
    service.get_news_article = news_read_result
    return service


@pytest.mark.asyncio
async def test_rest_contract_reads_use_operation_budgets(monkeypatch):
    from app.api.routes import trading as routes

    service = _service()
    quote, combo_history, generic_history = _queries()
    observed = []

    async def bounded(coro, *, seconds):
        observed.append(seconds)
        return await coro

    monkeypatch.setattr(routes, "_with_market_data_timeout", bounded)
    await routes.combo_contract_quote(quote, service, object())
    await routes.combo_contract_history(combo_history, service, object())
    await routes.combo_leg_history(combo_history, service, object())
    await routes.generic_contract_history(generic_history, service, object())

    assert observed == [service.combo_quote_total_timeout_seconds(2),
                        service.historical_total_timeout_seconds(3),
                        service.historical_total_timeout_seconds(2),
                        service.historical_request_timeout_seconds]


@pytest.mark.asyncio
async def test_mcp_contract_reads_use_operation_budgets(monkeypatch):
    from app import mcp_server

    service = _service()
    quote, combo_history, generic_history = _queries()
    observed = []

    @asynccontextmanager
    async def current_service():
        yield service

    async def bounded(coro, *, seconds=None):
        observed.append(seconds)
        return await coro

    monkeypatch.setattr(mcp_server, "current_trading_service", current_service)
    monkeypatch.setattr(mcp_server, "require_mcp_scopes", lambda _scopes: None)
    monkeypatch.setattr(mcp_server, "_with_market_data_timeout", bounded)
    await mcp_server.combo_contract_quote(quote)
    await mcp_server.combo_contract_history(combo_history)
    await mcp_server.combo_leg_history(combo_history)
    await mcp_server.generic_contract_history(generic_history)
    await mcp_server.news_providers()
    await mcp_server.historical_news(con_id=123, contract_sec_type="FUT")
    await mcp_server.news_article(provider_code="BRF", article_id="1")

    assert observed == [service.combo_quote_total_timeout_seconds(2),
                        service.historical_total_timeout_seconds(3),
                        service.historical_total_timeout_seconds(2),
                        service.historical_request_timeout_seconds,
                        service.single_broker_request_timeout_seconds,
                        service.historical_request_timeout_seconds,
                        service.single_broker_request_timeout_seconds]
