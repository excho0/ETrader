import asyncio

import pytest
from ib_async import IB

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.account_multi_observer import MAX_ROWS, AccountMultiObserver


class Client:
    def __init__(self, scenario="success"):
        self._settings = Settings(
            env="test", ib_request_timeout_seconds=0.02, ib_paper_account="DU123"
        )
        self._session_generation = 1
        self.connected_mode = "paper"
        self.connected = True
        self.ib = IB()
        self.accounts = ["DU123"]
        self.scenario = scenario
        self.next_id = 123
        self.cancelled = []
        self.account_calls = 0
        self.ib.client.getReqId = lambda: self.next_id
        self.ib.client.reqAccountUpdatesMulti = self.request
        self.ib.client.cancelAccountUpdatesMulti = self.cancel

    async def ensure_connected(self):
        pass

    def is_connected(self):
        return self.connected

    async def managed_accounts(self):
        self.account_calls += 1
        if self.account_calls > 1 and self.scenario == "reconnect":
            self._session_generation += 1
        if self.account_calls > 1 and self.scenario == "account_change":
            return ["DU999"]
        if self.account_calls > 1 and self.scenario == "late_error":
            self.ib.errorEvent.emit(123, 999, "PRIVATE_ERROR", None)
        return list(self.accounts)

    def cancel(self, req_id):
        self.cancelled.append(req_id)
        if self.scenario == "cancel_failure":
            raise RuntimeError("PRIVATE")

    def request(self, req_id, account, model, ledger_only):
        assert (req_id, account, model) == (self.next_id, "DU123", "")
        assert type(ledger_only) is bool
        if self.scenario in {"timeout", "cancelled"}:
            return
        if self.scenario == "error":
            self.ib.errorEvent.emit(req_id, 999, "PRIVATE_ERROR", None)
        if self.scenario == "wrong_account":
            account = "DU999"
        if self.scenario == "wrong_model":
            model = "different-model"
        if self.scenario == "not_ready":
            self.ib.wrapper.accountUpdateMulti(req_id, account, model, "accountReady", "false", "")
        count = MAX_ROWS + 1 if self.scenario == "overflow" else 2
        for _ in range(count):
            self.ib.wrapper.accountUpdateMulti(
                req_id, account, model, "CashBalance", "PRIVATE_VALUE", "EUR"
            )
        if self.scenario == "future_without_end_marker":
            self.ib.wrapper._endReq(req_id)
            return
        self.ib.wrapper.accountUpdateMultiEnd(req_id)


@pytest.mark.parametrize("ledger_only", [True, False])
async def test_selected_rows_preserve_duplicates_without_shared_cache_or_authority(ledger_only):
    client = Client()
    observer = AccountMultiObserver(client)
    observed = await observer.observe(account="DU123", ledger_only=ledger_only)
    assert len(observed.rows) == 2 and observed.rows[0] == observed.rows[1]
    assert observed.rows[0].account == "DU123" and observed.rows[0].modelCode == ""
    assert observed.end_marker_seen
    assert not observed.completeness_verified and not observed.broker_value_freshness_verified
    assert not observed.authorizes_execution and observed.ledger_only == ledger_only
    assert "DU123" not in repr(observed) and "PRIVATE_VALUE" not in repr(observed)
    assert client.ib.wrapper.accountValues == {} and client.cancelled == [123]
    assert 123 not in client.ib.wrapper._futures and 123 not in client.ib.wrapper._results


async def test_zero_is_a_valid_account_observation_request_identity():
    client = Client()
    client.next_id = 0
    observer = AccountMultiObserver(client)

    observed = await observer.observe(account="DU123", ledger_only=True)

    assert len(observed.rows) == 2
    assert client.cancelled == [0]
    assert 0 not in client.ib.wrapper._futures and 0 not in client.ib.wrapper._results


@pytest.mark.parametrize('malformed', ['missing_currency', 'invalid_request_id'])
async def test_malformed_decoded_row_fails_even_with_end_marker(malformed, caplog):
    client = Client()
    observer = AccountMultiObserver(client)
    decoder = client.ib.client.decoder
    def request(req_id, account, model, ledger_only):
        decoder.interpret(['73', '1', str(req_id), account, '', 'CashBalance', '1', 'USD'])
        bad = ['73', '1', str(req_id), account, '', 'CashBalance', 'PRIVATE_VALUE']
        if malformed == 'invalid_request_id':
            bad[2] = 'PRIVATE_INVALID_ID'
            bad.append('USD')
        decoder.interpret(bad)
        decoder.interpret(['74', '1', str(req_id)])
    client.ib.client.reqAccountUpdatesMulti = request
    with pytest.raises(TradingConnectionError, match='failed or was ambiguous'):
        await observer.observe(account='DU123', ledger_only=True)
    assert client.cancelled == [123]
    assert 'PRIVATE_VALUE' not in caplog.text and 'PRIVATE_INVALID_ID' not in caplog.text


async def test_foreign_decoded_rows_are_preserved_and_late_owned_rows_dropped():
    client = Client()
    observer = AccountMultiObserver(client)
    decoder = client.ib.client.decoder
    def request(req_id, account, model, ledger_only):
        decoder.interpret(['73', '1', '999', 'DUOTHER', '', 'CashBalance', '2', 'USD'])
        decoder.interpret(['73', '1', str(req_id), account, '', 'CashBalance', '1', 'USD'])
        decoder.interpret(['74', '1', str(req_id)])
    client.ib.client.reqAccountUpdatesMulti = request
    result = await observer.observe(account='DU123', ledger_only=True)
    assert len(result.rows) == 1 and result.rows[0].value == '1'
    assert ('DUOTHER', 'CashBalance', 'USD', '') in client.ib.wrapper.accountValues
    decoder.interpret(['73', '1', '123', 'DU123', '', 'CashBalance', 'LATE'])
    assert ('DU123', 'CashBalance', 'USD', '') not in client.ib.wrapper.accountValues


async def test_malformed_foreign_multi_row_is_dropped_without_logging_account_value(caplog):
    observer_client = Client()
    AccountMultiObserver(observer_client)
    observer_client.ib.client.decoder.interpret(
        ['73', '1', '999', 'DUOTHER', '', 'CashBalance', 'PRIVATE_FOREIGN_ACCOUNT_VALUE']
    )

    assert 'PRIVATE_FOREIGN_ACCOUNT_VALUE' not in caplog.text
    assert observer_client.ib.wrapper.accountValues == {}


async def test_replaced_decoder_handler_is_rejected():
    client = Client()
    observer = AccountMultiObserver(client)
    client.ib.client.decoder.handlers[73] = lambda fields: None
    with pytest.raises(TradingConnectionError, match='callbacks changed'):
        await observer.observe(account='DU123', ledger_only=True)


@pytest.mark.parametrize(
    "scenario",
    [
        "error",
        "wrong_account",
        "wrong_model",
        "not_ready",
        "future_without_end_marker",
        "overflow",
        "reconnect",
        "account_change",
        "late_error",
    ],
)
async def test_failed_or_ambiguous_observation_never_returns_data(scenario):
    client = Client(scenario)
    observer = AccountMultiObserver(client)
    with pytest.raises(TradingConnectionError):
        await observer.observe(account="DU123", ledger_only=True)
    assert client.cancelled == ([] if scenario == "reconnect" else [123]) and client.ib.wrapper.accountValues == {}
    assert 123 not in client.ib.wrapper._futures and 123 not in client.ib.wrapper._results


async def test_timeout_discards_late_rows_and_end_even_if_future_key_is_reused():
    client = Client("timeout")
    observer = AccountMultiObserver(client)
    with pytest.raises(TradingConnectionError):
        await observer.observe(account="DU123", ledger_only=True)
    assert client.cancelled == [123] and 123 not in client.ib.wrapper._futures
    future = client.ib.wrapper.startReq(123)
    client.ib.wrapper.accountUpdateMulti(123, "DU123", "", "CashBalance", "LATE_PRIVATE", "EUR")
    client.ib.wrapper.accountUpdateMultiEnd(123)
    assert not future.done() and client.ib.wrapper.accountValues == {}
    client.ib.wrapper._endReq(123)


async def test_owned_id_is_not_reused_after_reconnect():
    client = Client()
    observer = AccountMultiObserver(client)
    await observer.observe(account="DU123", ledger_only=True)
    client._session_generation += 1
    with pytest.raises(TradingConnectionError, match="reused"):
        await observer.observe(account="DU123", ledger_only=True)


async def test_task_cancellation_cleans_subscription_and_pending_future():
    client = Client("cancelled")
    observer = AccountMultiObserver(client)
    task = asyncio.create_task(observer.observe(account="DU123", ledger_only=True))
    while 123 not in observer.owned:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.cancelled == [123] and 123 not in client.ib.wrapper._futures


async def test_cancel_failure_poisoning_requires_reconnect():
    client = Client("cancel_failure")
    observer = AccountMultiObserver(client)
    with pytest.raises(TradingConnectionError, match="cancellation failed"):
        await observer.observe(account="DU123", ledger_only=True)
    with pytest.raises(TradingConnectionError, match="reconnect"):
        await observer.observe(account="DU123", ledger_only=True)
    client.scenario = "success"
    client._session_generation += 1
    client.next_id = 124
    assert len((await observer.observe(account="DU123", ledger_only=True)).rows) == 2


@pytest.mark.parametrize("account,mode", [("DU999", True), (" U123", True), ("DU123", None)])
async def test_invalid_scope_rejected_before_request(account, mode):
    client = Client()
    observer = AccountMultiObserver(client)
    with pytest.raises(TradingValidationError):
        await observer.observe(account=account, ledger_only=mode)
    assert not observer.owned and not client.cancelled


async def test_unowned_callbacks_are_forwarded_without_polluting_owned_rows():
    client = Client()
    observer = AccountMultiObserver(client)
    original_request = client.ib.client.reqAccountUpdatesMulti

    def request(req_id, account, model, ledger_only):
        client.ib.wrapper.accountUpdateMulti(
            req_id + 1, "DUOTHER", "", "CashBalance", "OTHER_VALUE", "EUR"
        )
        original_request(req_id, account, model, ledger_only)

    client.ib.client.reqAccountUpdatesMulti = request
    observed = await observer.observe(account="DU123", ledger_only=True)
    assert len(observed.rows) == 2 and all(row.account == "DU123" for row in observed.rows)
    assert len(client.ib.wrapper.accountValues) == 1
    assert next(iter(client.ib.wrapper.accountValues.values())).account == "DUOTHER"


@pytest.mark.parametrize("when", ["before", "during"])
async def test_replaced_callbacks_fail_closed(when):
    client = Client()
    observer = AccountMultiObserver(client)
    original_request = client.ib.client.reqAccountUpdatesMulti
    if when == "before":
        client.ib.wrapper.accountUpdateMulti = lambda *args: None
    else:

        def request(*args):
            original_request(*args)
            client.ib.wrapper.accountUpdateMulti = lambda *args: None

        client.ib.client.reqAccountUpdatesMulti = request
    with pytest.raises(TradingConnectionError, match="callbacks changed|ambiguous"):
        await observer.observe(account="DU123", ledger_only=True)
    assert client.cancelled == ([] if when == "before" else [123])


async def test_existing_request_identity_is_never_overwritten():
    client = Client()
    observer = AccountMultiObserver(client)
    existing = client.ib.wrapper.startReq(123)
    with pytest.raises(TradingConnectionError, match="conflicting"):
        await observer.observe(account="DU123", ledger_only=True)
    assert client.ib.wrapper._futures[123] is existing and not existing.done()
    assert not observer.owned and not client.cancelled
    client.ib.wrapper._endReq(123)


@pytest.mark.parametrize("when", ["before", "during"])
async def test_replacing_broker_client_never_returns_observation(when):
    client = Client()
    observer = AccountMultiObserver(client)
    original_ib = client.ib
    original_request = original_ib.client.reqAccountUpdatesMulti
    if when == "before":
        client.ib = IB()
    else:

        def request(*args):
            original_request(*args)
            client.ib = IB()

        original_ib.client.reqAccountUpdatesMulti = request
    with pytest.raises(TradingConnectionError, match="callbacks changed|ambiguous"):
        await observer.observe(account="DU123", ledger_only=True)
    assert client.cancelled == []


async def test_sequential_observations_have_distinct_requests_and_same_private_session_identity():
    client = Client()
    observer = AccountMultiObserver(client)
    first = await observer.observe(account="DU123", ledger_only=True)
    client.next_id += 1
    second = await observer.observe(account="DU123", ledger_only=False)
    assert (first.request_id, second.request_id) == (123, 124)
    assert first.observer_session_id == second.observer_session_id
    assert first.observer_session_id not in repr(first)

async def test_queue_wait_is_bounded_and_does_not_send():
    client = Client()
    observer = AccountMultiObserver(client)
    await observer.lock.acquire()
    try:
        with pytest.raises(TradingConnectionError, match="queue timed out"):
            await observer.observe(account="DU123", ledger_only=True)
    finally:
        observer.lock.release()
    assert not observer.owned and not client.cancelled


@pytest.mark.parametrize("phase", ["connection", "selection", "revalidation"])
async def test_dependency_failure_is_redacted_and_does_not_return_rows(phase):
    client = Client()
    observer = AccountMultiObserver(client)
    original_accounts = client.managed_accounts

    async def fail():
        raise RuntimeError("PRIVATE_BROKER_DETAIL")

    async def accounts():
        if phase == "selection" or (phase == "revalidation" and client.account_calls):
            await fail()
        return await original_accounts()

    if phase == "connection":
        client.ensure_connected = fail
    else:
        client.managed_accounts = accounts
    with pytest.raises(TradingConnectionError) as exc:
        await observer.observe(account="DU123", ledger_only=True)
    assert "PRIVATE_BROKER_DETAIL" not in str(exc.value)
    assert exc.value.__context__ is None
    assert client.cancelled == ([123] if phase == "revalidation" else [])


async def test_callback_replacement_during_selection_prevents_request():
    client = Client()
    observer = AccountMultiObserver(client)
    original = client.managed_accounts

    async def accounts():
        result = await original()
        client.ib.wrapper.accountUpdateMulti = lambda *args: None
        return result

    client.managed_accounts = accounts
    with pytest.raises(TradingConnectionError, match="callbacks changed"):
        await observer.observe(account="DU123", ledger_only=True)
    assert not observer.owned and not client.cancelled


async def test_end_does_not_resolve_another_request_future():
    client = Client("timeout")
    observer = AccountMultiObserver(client)
    task = asyncio.create_task(observer.observe(account="DU123", ledger_only=True))
    while 123 not in observer.owned:
        await asyncio.sleep(0)
    original = client.ib.wrapper._futures[123]
    unrelated = asyncio.get_running_loop().create_future()
    client.ib.wrapper._futures[123] = unrelated
    client.ib.wrapper.accountUpdateMultiEnd(123)
    assert not unrelated.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert observer.poisoned_generation == 1
    assert client.ib.wrapper._futures[123] is unrelated
    original.cancel()
    client.ib.wrapper._endReq(123)
