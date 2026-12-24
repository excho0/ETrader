import asyncio
import json

import pytest
from ib_async import IB
from ib_async._requests import ReqIdKey

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.account_multi_observer import AccountMultiObserver
from scripts.paper_aggregate_fx_comparison import MAX_ROWS, inspect_paper_aggregate_fx_comparison


class Gateway:
    def __init__(self, settings, *, scenario="success"):
        self._settings = settings
        self._session_generation = 1
        self.connected_mode = "paper"
        self.connected = False
        self.scenario = scenario
        self.account_calls = 0
        self.next_id = 120
        self.cancelled = []
        self._account_multi_observer = None
        self._account_summary_observer = None
        self.ib = IB()
        self.ib.client.getReqId = self.get_id
        self.ib.client.reqAccountUpdatesMulti = self.multi_request
        self.ib.client.cancelAccountUpdatesMulti = lambda req_id: self.cancelled.append(
            ("multi", req_id)
        )
        self.ib.client.reqAccountSummary = self.summary_request
        self.ib.client.cancelAccountSummary = self.cancel_summary

    def get_id(self):
        if self.scenario == "id_collision" and self.next_id == 121:
            return 121
        self.next_id += 1
        return self.next_id

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def ensure_connected(self):
        pass

    def is_connected(self):
        return self.connected

    async def managed_accounts(self):
        self.account_calls += 1
        if self.account_calls >= 4:
            if self.scenario == "account_change":
                return ["DUOTHER"]
            if self.scenario == "reconnect":
                self._session_generation += 1
            if self.scenario == "late":
                self.ib.wrapper.accountSummary(122, "All", "CashBalance", "LATE_PRIVATE", "XYZ")
        return ["DUSECRET"]

    async def observe_account_multi(self, *, account, ledger_only):
        if self._account_multi_observer is None:
            self._account_multi_observer = AccountMultiObserver(self)
        return await self._account_multi_observer.observe(account=account, ledger_only=ledger_only)

    def multi_request(self, req_id, account, model, ledger_only):
        assert account == "DUSECRET" and model == ""
        self.ib.wrapper.accountUpdateMulti(req_id, account, model, "CashBalance", "10.00", "EUR")
        self.ib.wrapper.accountUpdateMultiEnd(req_id)

    def summary_request(self, req_id, group, tags):
        assert (req_id, group, tags) == (122, "All", "$LEDGER:ALL")
        if self.scenario in ("timeout", "cancel"):
            return
        if self.scenario == "error":
            self.ib.errorEvent.emit(req_id, 999, "PRIVATE_ERROR", None)
        if self.scenario == "unrelated":
            self.ib.wrapper.accountSummary(req_id + 1, "All", "CashBalance", "UNRELATED", "GBP")
            self.ib.errorEvent.emit(req_id + 1, 999, "UNRELATED_ERROR", None)
        account = "DUSECRET" if self.scenario == "wrong_scope" else "All"
        value = "11" if self.scenario == "different" else "10.0"
        count = (
            MAX_ROWS + 1
            if self.scenario == "overflow"
            else 2
            if self.scenario == "duplicate"
            else 1
        )
        for _ in range(count):
            self.ib.wrapper.accountSummary(req_id, account, "CashBalance", value, "EUR")
        self.ib.wrapper.accountSummaryEnd(req_id)
        if self.scenario == "hook_changed":
            self.ib.wrapper.accountSummary = lambda *args: None

    def cancel_summary(self, req_id):
        self.cancelled.append(("summary", req_id))
        if self.scenario == "cancel_failure":
            raise RuntimeError("PRIVATE_ERROR")


def settings(**overrides):
    values = dict(
        env="test", ib_client_id=47994, ib_read_only=True,
        allow_paper_orders=False, allow_live_orders=False,
        enable_paper_margin_preview=False, ib_request_timeout_seconds=0.03
    )
    values.update(overrides)
    return Settings(**values)


@pytest.mark.parametrize(
    ("scenario", "category"),
    [
        ("success", "matched"),
        ("different", "different"),
        ("duplicate", "ambiguous"),
        ("late", "matched"),
        ("unrelated", "matched"),
    ],
)
async def test_redacted_comparison_preserves_scope_and_ambiguity(scenario, category):
    cfg = settings()
    client = Gateway(cfg, scenario=scenario)
    result = await inspect_paper_aggregate_fx_comparison(
        cfg, explicit_client_id="47994", client_factory=lambda _: client
    )
    assert result["counts_by_tag"]["CashBalance"][category] == 1
    assert not result["aggregate_attributed_to_selected"] and not result["coverage_verified"]
    assert not result["independently_corroborated"] and not result["authorizes_execution"]
    assert all(
        secret not in json.dumps(result) for secret in ("DUSECRET", "EUR", "10.0", "PRIVATE")
    )
    assert client.cancelled == [("multi", 121), ("summary", 122)] and not client.connected
    assert not client.ib.wrapper.requests.answering(ReqIdKey(122))


@pytest.mark.parametrize(
    "scenario", ["error", "wrong_scope", "overflow", "hook_changed", "account_change", "reconnect"]
)
async def test_error_or_ambiguous_scope_never_returns_comparison(scenario):
    cfg = settings()
    client = Gateway(cfg, scenario=scenario)
    with pytest.raises(TradingValidationError):
        await inspect_paper_aggregate_fx_comparison(
            cfg, explicit_client_id="47994", client_factory=lambda _: client
        )
    assert client.cancelled == [("multi", 121), ("summary", 122)] and not client.connected


async def test_existing_multi_request_identity_is_never_reused_for_summary():
    cfg = settings()
    client = Gateway(cfg, scenario="id_collision")
    with pytest.raises(TradingValidationError, match="identity"):
        await inspect_paper_aggregate_fx_comparison(
            cfg, explicit_client_id="47994", client_factory=lambda _: client
        )
    assert client.cancelled == [("multi", 121)] and not client.connected


async def test_timeout_and_cancellation_cleanup_summary_and_disconnect():
    cfg = settings()
    client = Gateway(cfg, scenario="timeout")
    with pytest.raises(asyncio.TimeoutError):
        await inspect_paper_aggregate_fx_comparison(
            cfg, explicit_client_id="47994", client_factory=lambda _: client
        )
    assert client.cancelled == [("multi", 121), ("summary", 122)] and not client.connected
    assert not client.ib.wrapper.requests.answering(ReqIdKey(122))
    client = Gateway(cfg, scenario="cancel")
    task = asyncio.create_task(
        inspect_paper_aggregate_fx_comparison(
            cfg, explicit_client_id="47994", client_factory=lambda _: client
        )
    )
    while not client.ib.wrapper.requests.answering(ReqIdKey(122)):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.cancelled == [("multi", 121), ("summary", 122)] and not client.connected


async def test_failed_summary_cancellation_disconnects_and_never_reports_success():
    cfg = settings()
    client = Gateway(cfg, scenario="cancel_failure")
    with pytest.raises(RuntimeError, match="PRIVATE_ERROR"):
        await inspect_paper_aggregate_fx_comparison(
            cfg, explicit_client_id="47994", client_factory=lambda _: client
        )
    assert not client.connected


async def test_unsafe_settings_never_open_a_connection():
    with pytest.raises(TradingValidationError):
        await inspect_paper_aggregate_fx_comparison(
            settings(ib_target_mode="live"),
            explicit_client_id="47994",
            client_factory=lambda _: pytest.fail("connected"),
        )
