import asyncio
import logging

import pytest
from ib_async import IB, PriceIncrement

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.market_rule_observer import MAX_BANDS, MarketRuleObserver


class Client:
    def __init__(self, scenario="success"):
        self._settings = Settings(env="test", ib_request_timeout_seconds=0.03)
        self._session_generation = 1
        self.connected = True
        self.ib = IB()
        self.scenario = scenario
        self.sent = []
        self.ib.client.reqMarketRule = self.request

    async def ensure_connected(self):
        pass

    def is_connected(self):
        return self.connected

    def request(self, rule_id):
        self.sent.append(rule_id)
        if self.scenario in {"timeout", "cancelled"}:
            return
        if self.scenario == "session_change":
            self._session_generation += 1
        if self.scenario == "error":
            self.ib.errorEvent.emit(rule_id, 999, "private broker error", None)
        if self.scenario == "foreign_future":
            self.foreign_future = self.ib.wrapper.startReq(f"marketRule-{rule_id}")
        rows = [PriceIncrement(1, 0.05), PriceIncrement(0, 0.01)]
        if self.scenario == "empty":
            rows = []
        if self.scenario == "bad":
            rows = [PriceIncrement(0, float("nan"))]
        if self.scenario == "duplicate_band":
            rows = [PriceIncrement(0, 0.01), PriceIncrement(0, 0.05)]
        if self.scenario == "overflow":
            rows = [PriceIncrement(i, 0.01) for i in range(MAX_BANDS + 1)]
        self.ib.wrapper.marketRule(rule_id, rows)
        if self.scenario == "duplicate_callback":
            self.ib.wrapper.marketRule(rule_id, [PriceIncrement(0, 999)])


async def test_success_is_sorted_cached_and_late_duplicate_is_ignored():
    client = Client("duplicate_callback")
    observer = MarketRuleObserver(client)
    first = await observer.observe(26)
    assert list(first.increments) == [PriceIncrement(0, 0.01), PriceIncrement(1, 0.05)]
    assert not first.from_cache and first.observed_at.tzinfo is not None
    assert "marketRule-26" not in client.ib.wrapper._futures
    assert "marketRule-26" not in client.ib.wrapper._results
    client.ib.wrapper.marketRule(26, [PriceIncrement(0, 888)])
    second = await observer.observe(26)
    assert (
        second.from_cache
        and second.observed_at == first.observed_at
        and second.increments == first.increments
    )
    assert client.sent == [26]


async def test_concurrent_same_rule_uses_one_broker_request():
    client = Client()
    observer = MarketRuleObserver(client)
    one, two = await asyncio.gather(observer.observe(26), observer.observe(26))
    assert client.sent == [26] and one.increments == two.increments
    assert {one.from_cache, two.from_cache} == {False, True}


async def test_timeout_suppresses_late_reply_and_does_not_complete_a_foreign_future():
    client = Client("timeout")
    observer = MarketRuleObserver(client)
    with pytest.raises(TradingConnectionError):
        await observer.observe(26)
    assert (
        "marketRule-26" not in client.ib.wrapper._futures
        and "marketRule-26" not in client.ib.wrapper._results
    )
    foreign = client.ib.wrapper.startReq("marketRule-26")
    client.ib.wrapper.marketRule(26, [PriceIncrement(0, 0.01)])
    assert not foreign.done()
    with pytest.raises(TradingConnectionError, match="new client"):
        await observer.observe(26)
    assert client.ib.wrapper._futures["marketRule-26"] is foreign and client.sent == [26]
    client.ib.wrapper._endReq("marketRule-26")


async def test_cancelled_request_does_not_allow_unsafe_retry():
    client = Client("cancelled")
    observer = MarketRuleObserver(client)
    task = asyncio.create_task(observer.observe(26))
    while not client.sent:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(TradingConnectionError, match="new client"):
        await observer.observe(26)
    assert "marketRule-26" not in client.ib.wrapper._futures


@pytest.mark.parametrize(
    "scenario", ["error", "bad", "duplicate_band", "overflow", "session_change"]
)
async def test_errors_invalid_bands_and_reconnect_fail_without_cache(scenario):
    client = Client(scenario)
    observer = MarketRuleObserver(client)
    with pytest.raises(TradingConnectionError):
        await observer.observe(26)
    assert 26 not in observer.cache and "marketRule-26" not in client.ib.wrapper._futures
    with pytest.raises(TradingConnectionError, match="new client"):
        await observer.observe(26)


async def test_existing_foreign_future_is_never_overwritten():
    client = Client()
    observer = MarketRuleObserver(client)
    foreign = client.ib.wrapper.startReq("marketRule-26")
    with pytest.raises(TradingConnectionError, match="already in use"):
        await observer.observe(26)
    assert (
        not foreign.done()
        and client.ib.wrapper._futures["marketRule-26"] is foreign
        and not client.sent
    )
    client.ib.wrapper._endReq("marketRule-26")


async def test_future_replaced_during_request_is_not_completed_or_deleted():
    client = Client("foreign_future")
    observer = MarketRuleObserver(client)
    with pytest.raises(TradingConnectionError, match="identity changed"):
        await observer.observe(26)
    assert (
        client.ib.wrapper._futures["marketRule-26"] is client.foreign_future
        and not client.foreign_future.done()
    )
    client.ib.wrapper._endReq("marketRule-26")


async def test_cached_rule_is_not_reused_across_reconnect():
    client = Client()
    observer = MarketRuleObserver(client)
    await observer.observe(26)
    client._session_generation += 1
    with pytest.raises(TradingConnectionError, match="new client"):
        await observer.observe(26)


async def test_empty_reply_remains_unavailable_and_cached():
    client = Client("empty")
    observer = MarketRuleObserver(client)
    first, second = await observer.observe(26), await observer.observe(26)
    assert first.increments == second.increments == () and second.from_cache and client.sent == [26]


@pytest.mark.parametrize("value", [0, -1, True, 2147483647, "26"])
async def test_invalid_rule_ids_never_send(value):
    client = Client()
    observer = MarketRuleObserver(client)
    with pytest.raises(TradingValidationError):
        await observer.observe(value)
    assert not client.sent


async def test_replaced_callback_or_ib_client_fails_closed():
    client = Client()
    observer = MarketRuleObserver(client)
    client.ib.wrapper.marketRule = lambda *args: None
    with pytest.raises(TradingConnectionError, match="identity"):
        await observer.observe(26)
    assert not client.sent


async def test_unowned_rule_callback_is_forwarded_to_its_existing_future():
    client = Client()
    observer = MarketRuleObserver(client)
    foreign = client.ib.wrapper.startReq("marketRule-27")
    original_request = client.ib.client.reqMarketRule

    def request(rule_id):
        client.ib.wrapper.marketRule(27, [PriceIncrement(0, 0.5)])
        original_request(rule_id)

    client.ib.client.reqMarketRule = request
    observed = await observer.observe(26)
    assert foreign.done() and foreign.result() == [PriceIncrement(0, 0.5)]
    assert observed.increments == (PriceIncrement(0, 0.01), PriceIncrement(1, 0.05))


async def test_other_rule_can_be_observed_after_one_rule_times_out():
    client = Client("timeout")
    observer = MarketRuleObserver(client)
    with pytest.raises(TradingConnectionError):
        await observer.observe(26)
    client.scenario = "success"
    result = await observer.observe(27)
    assert not result.from_cache and client.sent == [26, 27]
    with pytest.raises(TradingConnectionError, match="new client"):
        await observer.observe(26)


async def test_decoder_parse_failure_after_valid_band_invalidates_result_without_logging_frame(caplog):
    client = Client("timeout")
    observer = MarketRuleObserver(client)
    decoder = client.ib.client.decoder

    def request(rule_id):
        decoder.interpret(["93", "1", str(rule_id), "1", "0", "0.01"])
        decoder.interpret(["93", "1", str(rule_id), "1", "0", "PRIVATE_MARKET_RULE_CANARY"])
        decoder.interpret(["93", "1", str(rule_id), "0"])

    client.ib.client.reqMarketRule = request
    with caplog.at_level(logging.ERROR, logger="ib_async.Decoder"):
        with pytest.raises(TradingConnectionError):
            await observer.observe(26)

    assert observer.owned[26] is None
    assert "marketRule-26" not in client.ib.wrapper._futures
    assert "PRIVATE_MARKET_RULE_CANARY" not in caplog.text


async def test_decoder_rejects_bad_band_count_without_logging_raw_frame(caplog):
    client = Client("timeout")
    observer = MarketRuleObserver(client)
    decoder = client.ib.client.decoder

    def request(rule_id):
        decoder.interpret(["93", "1", str(rule_id), "513", *(["0", "0.01"] * 513)])
        decoder.interpret(["93", "1", str(rule_id), "0"])

    client.ib.client.reqMarketRule = request
    with caplog.at_level(logging.ERROR, logger="ib_async.Decoder"):
        with pytest.raises(TradingConnectionError):
            await observer.observe(26)
    assert "marketRule-26" not in client.ib.wrapper._futures
    assert "513" not in caplog.text

async def test_queue_timeout_does_not_send_a_request():
    client = Client()
    observer = MarketRuleObserver(client)
    await observer.lock.acquire()
    try:
        with pytest.raises(TradingConnectionError, match='queue timed out'):
            await observer.observe(26)
    finally:
        observer.lock.release()
    assert not observer.owned


async def test_connection_failure_is_redacted_without_exception_context():
    client = Client()
    observer = MarketRuleObserver(client)
    async def fail():
        raise RuntimeError('PRIVATE_BROKER_CANARY')
    client.ensure_connected = fail
    with pytest.raises(TradingConnectionError) as captured:
        await observer.observe(26)
    assert 'PRIVATE_BROKER_CANARY' not in str(captured.value)
    assert captured.value.__context__ is None
    assert not observer.owned
