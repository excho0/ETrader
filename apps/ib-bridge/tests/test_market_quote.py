from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.models.trading import InstrumentContractSpec
from app.services.trading import TradingService
from app.services.ib_client import IBGatewayClient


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
async def test_market_broker_error_payload_is_not_retained_or_exposed(caplog):
    import asyncio
    import logging
    from eventkit import Event
    from ib_async import Contract, Ticker

    secret = 'PRIVATE_BROKER_CANARY_0123456789'
    client = IBGatewayClient(Settings(env='test', ib_market_data_timeout_seconds=0.3))
    contract = Contract(conId=10, symbol='ABC', exchange='SMART')
    ticker = Ticker(contract=contract)
    event = Event()
    async def emit():
        await asyncio.sleep(0.01)
        event.emit(1, 354, secret, contract)
    def request(*_):
        asyncio.create_task(emit())
        return ticker
    client._ib = SimpleNamespace(errorEvent=event,
        wrapper=SimpleNamespace(tickers={}, ticker2ReqId={'mktData': {ticker: 1}}),
        reqMarketDataType=lambda _: None, reqMktData=request, cancelMktData=lambda _: None)
    async def connected(): pass
    client.ensure_connected = connected
    with caplog.at_level(logging.INFO, logger='uvicorn.app.ib'):
        snapshot = await client.request_market_data(contract, market_data_type=3)
    assert snapshot._etrader_market_data_errors == [(354, 'Broker details withheld')]
    assert secret not in repr(snapshot._etrader_market_data_errors)
    assert secret not in caplog.text
    with pytest.raises(ValueError, match='Market data error 354') as error:
        await client.request_delayed_market_data_with_retry(contract, symbol='ABC')
    assert secret not in str(error.value)


@pytest.mark.asyncio
async def test_retry_never_exposes_raw_text_even_if_a_ticker_is_supplied():
    from ib_async import Contract
    secret = 'PRIVATE_BROKER_CANARY_0123456789'
    client = IBGatewayClient(Settings(env='test'))
    async def request(*args, **kwargs):
        return SimpleNamespace(bid=float('nan'), ask=float('nan'), last=float('nan'),
                               close=float('nan'), _etrader_market_data_errors=[(354, secret)])
    client.request_market_data = request
    with pytest.raises(ValueError, match='Market data error 354') as error:
        await client.request_delayed_market_data_with_retry(Contract(symbol='ABC'), symbol='ABC')
    assert secret not in str(error.value)
