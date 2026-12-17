import asyncio
from datetime import UTC

import pytest

from app.core.errors import TradingConnectionError, TradingValidationError
from app.services import isolated_account_values as module
from app.services.isolated_account_values import IsolatedAccountValues, observe_isolated_account_values


class FakeEvent:
    def __init__(self):
        self.callbacks = []

    def connect(self, callback):
        self.callbacks.append(callback)

    def disconnect(self, callback):
        self.callbacks.remove(callback)


class FakeBroker:
    def __init__(self, scenario="normal"):
        self.wrapper = type("Wrapper", (), {})()
        self.wrapper.reset = lambda: None
        self.errorEvent = FakeEvent()
        self.client = type("Client", (), {})()
        self.client.ready = False
        self.client._onSocketHasData = lambda _data: None
        self.client.conn = type("Connection", (), {})()
        self.client.conn.hasData = FakeEvent()
        self.client.conn.hasData.disconnect = lambda _callback: None
        self.scenario = scenario
        async def connect_async(_host, _port, _client_id, _timeout):
            self.client.ready = True
        self.client.connectAsync = connect_async
        self.client.getAccounts = lambda: ["DU_TEST"]
        self.client.isReady = lambda: self.client.ready
        self.client.disconnect = lambda: setattr(self.client, "ready", False)
        def request_updates(subscribe, account):
            assert subscribe is True and account == "DU_TEST"
            if self.scenario == "normal":
                self.wrapper.updateAccountValue("NetLiquidation", "100", "USD", account)
                self.wrapper.accountDownloadEnd(account)
            elif self.scenario == "foreign_account":
                self.wrapper.updateAccountValue("NetLiquidation", "100", "USD", "DU_OTHER")
                self.wrapper.accountDownloadEnd(account)
            elif self.scenario == "empty":
                self.wrapper.accountDownloadEnd(account)
        self.client.reqAccountUpdates = request_updates

    def managedAccounts(self):
        return ["DU_TEST"]


async def test_isolated_account_updates_returns_bounded_account_values(monkeypatch):
    fake = FakeBroker()
    monkeypatch.setattr(module, "_install_wire_limit", lambda *_: None)

    rows, observed_at = await observe_isolated_account_values(
        host="ib-tws", port=7499, client_id=232, account="DU_TEST", timeout=1,
        broker_factory=lambda: fake,
    )

    assert len(rows) == 1
    assert rows[0].tag == "NetLiquidation"
    assert rows[0].value == "100"
    assert rows[0].account == "DU_TEST"
    assert observed_at.tzinfo == UTC
    assert not fake.client.ready
    assert not fake.errorEvent.callbacks


@pytest.mark.parametrize("scenario", ["foreign_account", "empty"])
async def test_isolated_account_updates_rejects_incomplete_scope(scenario, monkeypatch):
    fake = FakeBroker(scenario)
    monkeypatch.setattr(module, "_install_wire_limit", lambda *_: None)

    with pytest.raises(TradingConnectionError):
        await observe_isolated_account_values(
            host="ib-tws", port=7499, client_id=232, account="DU_TEST", timeout=1,
            broker_factory=lambda: fake,
        )
    assert not fake.client.ready


async def test_isolated_account_updates_timeout_closes_connection(monkeypatch):
    fake = FakeBroker("timeout")
    monkeypatch.setattr(module, "_install_wire_limit", lambda *_: None)

    with pytest.raises(TradingConnectionError, match="snapshot timed out"):
        await observe_isolated_account_values(
            host="ib-tws", port=7499, client_id=232, account="DU_TEST", timeout=0.01,
            broker_factory=lambda: fake,
        )
    assert not fake.client.ready
    assert not fake.errorEvent.callbacks


async def test_account_value_collector_rejects_oversized_and_malformed_rows():
    collector = IsolatedAccountValues("DU_TEST")
    collector.on_value("NetLiquidation", "x" * (module.MAX_VALUE_LENGTH + 1), "USD", "DU_TEST")
    with pytest.raises(TradingConnectionError, match="invalid data"):
        await collector.future

    collector = IsolatedAccountValues("DU_TEST")
    for _ in range(module.MAX_ROWS):
        collector.on_value("CashBalance", "1", "USD", "DU_TEST")
    collector.on_value("CashBalance", "1", "USD", "DU_TEST")
    with pytest.raises(TradingConnectionError, match="observation limit"):
        await collector.future


async def test_account_value_collector_ignores_known_connection_status_codes():
    collector = IsolatedAccountValues("DU_TEST")
    collector.on_error(-1, 2104, "private broker details", None)
    assert not collector.future.done()
    collector.on_error(-1, 321, "private broker details", None)
    with pytest.raises(TradingConnectionError, match="rejected"):
        await collector.future


async def test_gateway_uses_reserved_id_and_serialized_isolated_path(monkeypatch):
    from datetime import datetime

    from app.core.config import Settings
    from app.services.ib_client import IBGatewayClient

    bridge = IBGatewayClient(Settings(env="test", ib_execution_observer_client_id=232))
    bridge._ib = object()
    bridge._session_generation = 5
    bridge._connected_host = "ib-tws"
    bridge._connected_port = 7499
    bridge._connected_mode = "paper"
    bridge.ensure_connected = lambda: asyncio.sleep(0)
    bridge.is_connected = lambda: True
    bridge.managed_accounts = lambda: _managed_accounts()
    calls = []
    observed_at = datetime.now(UTC)

    async def observe(**kwargs):
        calls.append(kwargs)
        return [], observed_at

    async def _managed_accounts():
        return ["DU_TEST"]

    monkeypatch.setattr(module, "observe_isolated_account_values", observe)
    rows, received = await bridge.observe_account_summary(account="DU_TEST")

    assert rows == [] and received == observed_at
    assert calls == [{
        "host": "ib-tws", "port": 7499, "client_id": 232, "account": "DU_TEST",
        "timeout": bridge._settings.ib_request_timeout_seconds,
    }]


async def test_gateway_requires_reserved_id_distinct_from_primary():
    from app.core.config import Settings
    from app.services.ib_client import IBGatewayClient

    bridge = IBGatewayClient(Settings(env="test", ib_execution_observer_client_id=11))
    bridge.ensure_connected = lambda: asyncio.sleep(0)
    with pytest.raises(TradingValidationError, match="reserved broker observer"):
        await bridge.observe_account_summary(account="DU_TEST")
