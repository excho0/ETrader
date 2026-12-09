import pytest
from ib_async import Contract, IB

from app.core.config import Settings
from app.core.errors import TradingConnectionError
from app.services.ib_client import IBGatewayClient
from app.services.risk_market_data_decoder_guard import RiskMarketDataDecoderGuard


def make_guard():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    client._session_generation = 1
    guard = RiskMarketDataDecoderGuard(client, broker, generation=1)
    client._risk_market_data_decoder_guard = guard
    return client, broker, guard


@pytest.mark.parametrize("message_id", [1, 2, 21, 99])
def test_malformed_market_data_callbacks_fail_closed_without_logging(message_id, caplog):
    client, broker, guard = make_guard()

    broker.client.decoder.interpret([str(message_id), "PRIVATE_TICK_CANARY"])

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        guard.require_healthy(1)
    assert "PRIVATE_TICK_CANARY" not in caplog.text
    guard.restore()


@pytest.mark.parametrize("frame", [
    ["2", "6", "100", "0", "PRIVATE_SIZE_CANARY"],
    ["2", "6", "100", "0"],
])
def test_malformed_tick_size_is_rejected_without_raw_frame_logging(frame, caplog):
    client, broker, guard = make_guard()

    broker.client.decoder.interpret(frame)

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        guard.require_healthy(1)
    assert "PRIVATE_SIZE_CANARY" not in caplog.text
    guard.restore()


def test_valid_tick_size_callback_is_preserved():
    client, broker, guard = make_guard()
    received = []
    broker.wrapper.tickSize = lambda req_id, tick_type, size: received.append((req_id, tick_type, size))

    broker.client.decoder.interpret(["2", "6", "100", "0", "5.0"])

    guard.require_healthy(1)
    assert received == [(100, 0, 5.0)]
    guard.restore()


def test_valid_unrelated_decoder_callback_does_not_poison_market_data():
    client, broker, guard = make_guard()

    broker.client.decoder.interpret(["85", "1", "BRF", "Provider"])

    guard.require_healthy(1)
    guard.restore()


async def test_malformed_tick_blocks_market_data_request_until_reconnect():
    client, broker, guard = make_guard()

    async def connected():
        return None

    client.ensure_connected = connected
    broker.client.decoder.interpret(["1", "PRIVATE_TICK_CANARY"])

    with pytest.raises(TradingConnectionError, match="market-data observation is invalid"):
        await client.request_market_data(Contract(conId=123), market_data_type=1)
    assert not broker.wrapper.ticker2ReqId.get("mktData")
    guard.restore()


def test_guard_restores_only_handlers_it_still_owns():
    client, broker, guard = make_guard()

    def replacement(_fields):
        return None

    broker.client.decoder.handlers[1] = replacement

    guard.restore()

    assert broker.client.decoder.handlers[1] is replacement
    assert broker.client.decoder.handlers[21] is guard.originals[21]
    assert broker.client.decoder.handlers[99] is guard.originals[99]
