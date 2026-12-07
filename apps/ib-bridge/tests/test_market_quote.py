from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.models.trading import InstrumentContractSpec
from app.services.trading import TradingService
from app.services.ib_client import IBGatewayClient


def test_unset_and_nonpositive_ticker_prices_do_not_count_as_quotes() -> None:
    ticker = SimpleNamespace(bid=-1, ask=0, last=float("nan"), close=-1)
    assert not IBGatewayClient.ticker_has_value(ticker)
    ticker.ask = 10
    assert IBGatewayClient.ticker_has_value(ticker)
    assert TradingService._normalize_positive_price(-1) is None


@pytest.mark.asyncio
async def test_closed_venue_still_returns_delayed_quote_when_market_data_exists() -> None:
    service = TradingService(Settings(env="test"))
    service._read_cache.clear()

    async def closed_note(_spec: InstrumentContractSpec) -> str | None:
        return "NMS is currently closed per IB trading hours"

    async def market_quote(_spec: InstrumentContractSpec) -> dict[str, object]:
        return {
            "ticker": SimpleNamespace(bid=100.0, ask=100.2, last=100.1, close=99.5),
            "data_mode": "delayed",
        }

    service._instrument_closed_note = closed_note  # type: ignore[method-assign]
    service._client = SimpleNamespace(market_quote=market_quote)

    quote = await service.get_market_quote(InstrumentContractSpec(symbol="AAPL"))

    assert quote.data_mode == "delayed"
    assert quote.quote_available is True
    assert quote.last == 100.1
    assert quote.availability_note == "NMS is currently closed per IB trading hours"


@pytest.mark.asyncio
async def test_closed_venue_note_is_preserved_when_quote_unavailable() -> None:
    service = TradingService(Settings(env="test"))
    service._read_cache.clear()

    async def closed_note(_spec: InstrumentContractSpec) -> str | None:
        return "NMS is currently closed per IB trading hours"

    async def market_quote(_spec: InstrumentContractSpec) -> dict[str, object]:
        raise ValueError("Market data error 10089 for symbol=AAPL")

    service._instrument_closed_note = closed_note  # type: ignore[method-assign]
    service._client = SimpleNamespace(market_quote=market_quote)

    quote = await service.get_market_quote(InstrumentContractSpec(symbol="AAPL"))

    assert quote.data_mode == "unavailable"
    assert quote.quote_available is False
    assert quote.availability_note == (
        "Market data error 10089 for symbol=AAPL | "
        "NMS is currently closed per IB trading hours"
    )


@pytest.mark.asyncio
async def test_market_snapshot_cache_is_bound_to_connection_generation() -> None:
    service = TradingService(Settings(env="test"))
    async def closed_note(_spec): return None
    calls = []
    async def market_quote(_spec):
        calls.append(client._session_generation)
        return {"ticker": SimpleNamespace(contract=SimpleNamespace(conId=client._session_generation),
                  bid=100.0, ask=100.2, last=100.1, close=99.5), "data_mode": "live"}
    client = SimpleNamespace(market_quote=market_quote, _session_generation=1)
    service._instrument_closed_note = closed_note
    service._client = client
    first = await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))
    assert first.con_id == 1
    assert (await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))).con_id == 1
    client._session_generation = 2
    assert (await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))).con_id == 2
    assert calls == [1, 2]
