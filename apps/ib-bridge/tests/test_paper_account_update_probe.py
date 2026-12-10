import asyncio
import json
from types import SimpleNamespace

import pytest
from ib_async import StartupFetchNONE

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from scripts.paper_account_update_probe import inspect_paper_account_update


class Event:
    def __init__(self):
        self.listeners = []

    def connect(self, listener):
        self.listeners.append(listener)

    def disconnect(self, listener):
        self.listeners.remove(listener)

    def emit(self, *args):
        for listener in list(self.listeners):
            listener(*args)


class Broker:
    def __init__(self, scenario="success"):
        self.scenario = scenario
        self.connected = False
        self.accounts = ["DU123"]
        self.cancelled = []
        self.errorEvent = Event()
        self.wrapper = SimpleNamespace(
            updateAccountValue=lambda *args: None,
            updatePortfolio=lambda *args: None,
            updateAccountTime=lambda *args: None,
            accountDownloadEnd=lambda *args: None,
        )
        self.client = SimpleNamespace(reqAccountUpdates=self.request)

    async def connectAsync(self, host, port, *, clientId, timeout, readonly, account, fetchFields):
        assert (host, port, clientId, readonly, account, fetchFields) == (
            "paper-host", 7497, 12, True, "DU123", StartupFetchNONE
        )
        self.connected = True

    def managedAccounts(self):
        if self.scenario == "account_change" and self.cancelled:
            return ["DU999"]
        return list(self.accounts)

    def isConnected(self):
        return self.connected

    def disconnect(self):
        self.connected = False

    def request(self, subscribe, account):
        assert account == "DU123"
        self.cancelled.append(subscribe)
        if not subscribe or self.scenario == "timeout":
            return
        if self.scenario == "error":
            self.errorEvent.emit(0, 999, "PRIVATE_ERROR", None)
        if self.scenario == "wrong_account":
            self.wrapper.updateAccountValue("CashBalance", "PRIVATE_BALANCE", "USD", "DU999")
            self.wrapper.accountDownloadEnd("DU999")
            return
        self.wrapper.updateAccountValue("CashBalance", "PRIVATE_BALANCE", "USD", "DU123")
        self.wrapper.updatePortfolio(SimpleNamespace(secType="STK"), 1.0, 10.0, 10.0, 9.0, 1.0, 0.0, "DU123")
        if self.scenario != "missing_time":
            self.wrapper.updateAccountTime("12:34")
        self.wrapper.accountDownloadEnd("DU123")


def settings(**overrides):
    values = {
        "env": "test", "ib_target_mode": "paper", "ib_client_id": 11, "ib_paper_account": "DU123",
        "ib_read_only": True, "allow_paper_orders": False, "allow_live_orders": False,
        "enable_paper_margin_preview": False, "ib_request_timeout_seconds": 0.02,
    }
    values.update(overrides)
    return Settings(**values)


def candidate_factory():
    return [{"backend": "tws", "mode": "paper", "host": "paper-host", "port": 7497}]


@pytest.mark.asyncio
async def test_probe_returns_only_callback_metadata_and_never_authorizes_execution():
    broker = Broker()
    result = await inspect_paper_account_update(
        settings(), explicit_observer_client_id="12", explicit_primary_client_id="11",
        broker_factory=lambda: broker, candidates_factory=candidate_factory,
    )
    assert result["account_value_row_count"] == 1 and result["portfolio_row_count"] == 1
    assert result["broker_time_shape"] == "time_of_day"
    assert result["account_download_complete"] is True
    assert result["broker_value_freshness_verified"] is False
    assert result["account_completeness_verified"] is False and result["authorizes_execution"] is False
    assert broker.cancelled == [True, False] and not broker.connected
    serialized = json.dumps(result)
    assert all(secret not in serialized for secret in ("DU123", "PRIVATE_BALANCE", "USD"))
    # A timestamp can naturally contain the numeric substring "10.0" when
    # the callback arrives during second 10; check that fixture value only in
    # the fields that could otherwise contain broker data.
    non_timestamp_metadata = {key: value for key, value in result.items()
                              if key != "broker_time_received_at"}
    assert "10.0" not in json.dumps(non_timestamp_metadata)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["error", "wrong_account", "missing_time", "account_change"])
async def test_ambiguous_observation_fails_and_cleans_up(scenario):
    broker = Broker(scenario)
    with pytest.raises((TradingConnectionError, TradingValidationError)):
        await inspect_paper_account_update(
            settings(), explicit_observer_client_id="12", explicit_primary_client_id="11",
            broker_factory=lambda: broker, candidates_factory=candidate_factory,
        )
    assert broker.cancelled == [True, False] and not broker.connected


@pytest.mark.asyncio
async def test_timeout_cancels_subscription_and_disconnects():
    broker = Broker("timeout")
    with pytest.raises(asyncio.TimeoutError):
        await inspect_paper_account_update(
            settings(), explicit_observer_client_id="12", explicit_primary_client_id="11",
            broker_factory=lambda: broker, candidates_factory=candidate_factory,
        )
    assert broker.cancelled == [True, False] and not broker.connected


@pytest.mark.asyncio
@pytest.mark.parametrize("observer_id", [None, "0", "11", "bad"])
async def test_invalid_or_reused_client_id_rejected_before_connect(observer_id):
    with pytest.raises(TradingValidationError):
        await inspect_paper_account_update(
            settings(), explicit_observer_client_id=observer_id, explicit_primary_client_id="11",
            broker_factory=lambda: pytest.fail("connected"), candidates_factory=candidate_factory,
        )


@pytest.mark.asyncio
async def test_unsafe_settings_rejected_before_connect():
    with pytest.raises(TradingValidationError):
        await inspect_paper_account_update(
            settings(ib_read_only=False), explicit_observer_client_id="12", explicit_primary_client_id="11",
            broker_factory=lambda: pytest.fail("connected"), candidates_factory=candidate_factory,
        )


@pytest.mark.asyncio
async def test_no_live_target_is_attempted():
    with pytest.raises(TradingValidationError, match="No Paper broker"):
        await inspect_paper_account_update(
            settings(), explicit_observer_client_id="12", explicit_primary_client_id="11",
            broker_factory=lambda: pytest.fail("connected"),
            candidates_factory=lambda: [{"backend": "tws", "mode": "live", "host": "live", "port": 7496}],
        )
