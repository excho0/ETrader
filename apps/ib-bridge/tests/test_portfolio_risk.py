from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.services.trading import TradingService


def value(tag, value, currency, account="DU1"):
    return SimpleNamespace(tag=tag, value=str(value), currency=currency, account=account)


@pytest.mark.asyncio
async def test_portfolio_uses_broker_value_and_converts_to_base():
    contract = SimpleNamespace(conId=42, symbol="INTC", currency="USD", secType="STK")
    position = SimpleNamespace(account="DU1", contract=contract, position=4, avgCost=124.75)
    portfolio = SimpleNamespace(account="DU1", contract=contract, position=4, marketPrice=55.295, marketValue=221.18)
    summary = [value("NetLiquidation", 3380574.43, "ILS"), value("ExchangeRate", 3.3066199, "USD", "All")]

    class Client:
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return summary

    service = TradingService(Settings(env="test"))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()
    assert result.valuation_complete
    assert result.base_currency == "ILS"
    assert result.items[0].estimated_notional == pytest.approx(221.18)
    assert result.total_gross_notional == pytest.approx(221.18 * 3.3066199)
    assert result.items[0].concentration_percent == pytest.approx(221.18 * 3.3066199 / 3380574.43 * 100)

    portfolio.position = 3
    missing = await service.get_portfolio_risk_snapshot()
    assert not missing.valuation_complete
    assert missing.total_gross_notional is None
    assert missing.items[0].estimated_notional is None
    assert missing.warnings

    portfolio.position = 4
    summary.pop()
    missing_rate = await service.get_portfolio_risk_snapshot()
    assert missing_rate.items[0].estimated_notional == pytest.approx(221.18)
    assert missing_rate.items[0].concentration_percent is None
    assert missing_rate.total_gross_notional is None
    assert not missing_rate.valuation_complete
