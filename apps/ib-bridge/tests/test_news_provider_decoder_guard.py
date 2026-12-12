from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.ib_client import IBGatewayClient
from ib_async._requests import RequestRegistry, SingletonKey


def connected_client(timeout=0.05):
    client = IBGatewayClient(Settings(env="test", ib_request_timeout_seconds=timeout))
    client.ensure_connected = AsyncMock()
    client.is_connected = lambda: True
    client._session_generation = 1
    return client


def provider_frame(decoder, rows):
    proto = decoder._protoDispatch[85].protoClass()
    for code, name in rows:
        item = proto.newsProviders.add()
        item.providerCode = code
        item.providerName = name
    decoder.processProtoBuf(85, proto.SerializeToString())


@pytest.mark.asyncio
async def test_news_provider_decoder_returns_a_bounded_catalog(monkeypatch):
    client = connected_client()
    decoder = client.ib.client.decoder
    monkeypatch.setattr(
        client.ib.client,
        "reqNewsProviders",
        lambda: provider_frame(decoder, [("BZ", "Benzinga Pro"), ("DJNL", "Dow Jones")]),
    )

    providers = await client.news_providers()

    assert [(row.code, row.name) for row in providers] == [
        ("BZ", "Benzinga Pro"),
        ("DJNL", "Dow Jones"),
    ]


@pytest.mark.asyncio
async def test_malformed_news_provider_frame_fails_closed_without_raw_log(monkeypatch, caplog):
    client = connected_client()
    decoder = client.ib.client.decoder
    monkeypatch.setattr(
        client.ib.client,
        "reqNewsProviders",
        lambda: provider_frame(decoder, [("BZ", "SECRET_CANARY" + "x" * 513)]),
    )

    with pytest.raises(TradingConnectionError, match="reconnect"):
        await client.news_providers()

    assert "SECRET_CANARY" not in caplog.text
    key = SingletonKey("newsProviders")
    assert client.ib.wrapper.requests.answering(key)
    with pytest.raises(TradingConnectionError, match="until reconnect"):
        await client.news_providers()

    # A late response from the retired request is discarded by the tombstone.
    provider_frame(decoder, [("BZ", "Late provider")])
    assert not client.ib.wrapper.requests.answering(key)


@pytest.mark.asyncio
async def test_news_provider_request_recovers_after_session_reconnect(monkeypatch):
    client = connected_client()
    decoder = client.ib.client.decoder
    calls = 0

    def request():
        nonlocal calls
        calls += 1
        if calls > 1:
            provider_frame(decoder, [("BZ", "Benzinga Pro"), ("DJNL", "Dow Jones")])

    monkeypatch.setattr(
        client.ib.client,
        "reqNewsProviders",
        request,
    )
    with pytest.raises(TradingConnectionError, match="reconnect"):
        await client.news_providers()

    client._session_generation += 1
    client.ib.wrapper.requests = RequestRegistry()
    assert [row.code for row in await client.news_providers()] == ["BZ", "DJNL"]


@pytest.mark.asyncio
async def test_news_provider_rejects_invalid_timeout_before_connecting():
    settings = Settings(env="test").model_copy(update={"ib_request_timeout_seconds": float("inf")})
    client = IBGatewayClient(settings)
    client.ensure_connected = AsyncMock()
    with pytest.raises(TradingValidationError, match="finite timeout"):
        await client.news_providers()
    client.ensure_connected.assert_not_awaited()
