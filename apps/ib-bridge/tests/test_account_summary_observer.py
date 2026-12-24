import asyncio
import logging

import pytest

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.account_summary_observer import AccountSummaryObserver, MAX_ROWS, TAGS
from app.services.ib_client import IBGatewayClient
from ib_async._requests import Request, ReqIdKey


def replace_request(registry, req_id, future):
    key = ReqIdKey(req_id)
    registry._reqs[key] = Request(key=key, future=future, container=[])


def process_summary_frame(decoder, fields):
    message_id = int(fields[0])
    proto = decoder._protoDispatch[message_id].protoClass()
    if message_id == 63:
        if len(fields) > 2 and fields[2].isdigit():
            proto.reqId = int(fields[2])
        if len(fields) > 3:
            proto.account = fields[3]
        if len(fields) > 4:
            proto.tag = fields[4]
        if len(fields) > 5:
            proto.value = fields[5]
        if len(fields) > 6:
            proto.currency = fields[6]
    elif message_id == 64 and len(fields) > 2 and fields[2].isdigit():
        proto.reqId = int(fields[2])
    decoder.processProtoBuf(message_id, proto.SerializeToString())


class FakeBroker:
    def __init__(self, scenario='normal'):
        self.bridge = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=.02))
        self.ib = self.bridge.ib
        self.connected = True
        self.generation = 1
        self.accounts = ['DUSECRET']
        self.scenario = scenario
        self.next_id = 100
        self.cancelled = []
        self.bridge._session_generation = self.generation
        self.bridge.is_connected = lambda: self.connected
        async def ensure(): pass
        async def managed(): return list(self.accounts)
        self.bridge.ensure_connected = ensure
        self.bridge.managed_accounts = managed
        # These tests exercise the legacy decoder hook in isolation. The
        # production gateway path now uses a disposable account-values client.
        self.legacy_observer = AccountSummaryObserver(self.bridge)
        self.bridge.observe_account_summary = self.legacy_observer.observe
        self.ib.client.getReqId = self.get_id
        self.ib.client.reqAccountSummary = self.request
        self.ib.client.cancelAccountSummary = self.cancel

    def get_id(self):
        self.next_id += 1
        return self.next_id

    def request(self, req_id, group, tags):
        assert group == 'All' and tags == TAGS
        if self.scenario == 'timeout':
            return
        if self.scenario == 'error':
            self.ib.errorEvent.emit(req_id, 999, 'private error', None)
        self.ib.wrapper.accountSummary(req_id + 999, 'DUOTHER', 'NetLiquidation', 'unrelated', 'USD')
        if self.scenario == 'multi_account':
            for account in self.accounts:
                self.ib.wrapper.accountSummary(req_id, account, 'NetLiquidation', 'private', 'USD')
            self.ib.wrapper.accountSummaryEnd(req_id)
            return
        if self.scenario == 'unknown_owned_account':
            self.ib.wrapper.accountSummary(req_id, 'DUOTHER', 'NetLiquidation', 'private', 'USD')
            self.ib.wrapper.accountSummaryEnd(req_id)
            return
        if self.scenario in ('aggregate_and_direct', 'aggregate_only'):
            if self.scenario == 'aggregate_and_direct':
                self.ib.wrapper.accountSummary(req_id, 'DUSECRET', 'NetLiquidation', 'private', 'USD')
            self.ib.wrapper.accountSummary(req_id, 'All', '$LEDGER', 'aggregate', 'USD')
            self.ib.wrapper.accountSummaryEnd(req_id)
            return
        count = MAX_ROWS + 1 if self.scenario == 'overflow' else 1
        for _ in range(count):
            self.ib.wrapper.accountSummary(req_id, 'DUSECRET', 'NetLiquidation', 'private', 'USD')
        if self.scenario == 'session_change':
            self.bridge._session_generation += 1
        self.ib.wrapper.accountSummaryEnd(req_id)

    def cancel(self, req_id):
        self.cancelled.append(req_id)
        if self.scenario == 'cancel_failure':
            raise OSError('private')


async def test_observation_is_request_scoped_and_late_rows_do_not_pollute_cache():
    fake = FakeBroker()
    rows, observed_at = await fake.bridge.observe_account_summary(account='DUSECRET')
    assert len(rows) == 1 and rows[0].value == 'private' and observed_at.tzinfo is not None
    assert fake.cancelled == [101]
    assert ('DUSECRET', 'NetLiquidation', 'USD') not in fake.ib.wrapper.acctSummary
    assert ('DUOTHER', 'NetLiquidation', 'USD') in fake.ib.wrapper.acctSummary
    fake.ib.wrapper.accountSummary(101, 'DUSECRET', 'NetLiquidation', 'late', 'USD')
    assert ('DUSECRET', 'NetLiquidation', 'USD') not in fake.ib.wrapper.acctSummary


async def test_zero_is_a_valid_broker_request_identity():
    fake = FakeBroker()
    # Use ib_async's actual allocator with the protocol's zero lower bound.
    del fake.ib.client.getReqId
    fake.ib.client._apiReady = True
    fake.ib.client._reqIdSeq = 0

    def request(req_id, group, tags):
        assert req_id == 0 and group == 'All' and tags == TAGS
        process_summary_frame(fake.ib.client.decoder,
            ['63', '1', str(req_id), 'DUSECRET', 'NetLiquidation', 'private', 'USD'])
        process_summary_frame(fake.ib.client.decoder, ['64', '1', str(req_id)])

    fake.ib.client.reqAccountSummary = request

    rows, _observed_at = await fake.bridge.observe_account_summary(account='DUSECRET')

    assert len(rows) == 1 and rows[0].value == 'private'
    assert fake.cancelled == [0]
    assert fake.ib.client._reqIdSeq == 1
    assert fake.ib.wrapper.requests.get(ReqIdKey(0)) is None


async def test_unexpected_observation_failure_logs_only_safe_state(caplog):
    fake = FakeBroker()

    def fail_with_private_detail(_req_id, _group, _tags):
        raise RuntimeError('private account detail')

    fake.ib.client.reqAccountSummary = fail_with_private_detail
    with caplog.at_level(logging.WARNING, logger='uvicorn.app.account_summary'):
        with pytest.raises(TradingConnectionError, match='Broker account summary observation failed'):
            await fake.bridge.observe_account_summary(account='DUSECRET')

    assert 'exception=RuntimeError' in caplog.text
    assert 'rows=0' in caplog.text
    assert 'ended=False' in caplog.text
    assert 'private account detail' not in caplog.text
    assert 'DUSECRET' not in caplog.text


async def test_observation_skips_request_id_owned_by_other_sdk_request():
    fake = FakeBroker()
    occupied_id = 101
    fake.next_id = occupied_id - 1
    key = ReqIdKey(occupied_id)
    registry = fake.ib.wrapper.requests
    foreign_request = registry.open(key)

    rows, _observed_at = await fake.bridge.observe_account_summary(account='DUSECRET')

    assert len(rows) == 1 and rows[0].value == 'private'
    assert fake.cancelled == [occupied_id + 1]
    assert registry.get(key) is foreign_request
    assert not registry.answering(ReqIdKey(occupied_id + 1))
    registry.cancel(key, 'test cleanup', sent=False)


@pytest.mark.parametrize('request_id', [-1, True, 2_147_483_647, '101', None])
async def test_invalid_request_identity_is_rejected_before_broker_request(request_id):
    fake = FakeBroker()
    fake.ib.client.getReqId = lambda: request_id
    sent = []
    fake.ib.client.reqAccountSummary = lambda *args: sent.append(args)

    with pytest.raises(TradingConnectionError, match='Invalid broker request identity'):
        await fake.bridge.observe_account_summary(account='DUSECRET')

    assert sent == []
    assert fake.cancelled == []
    assert not fake.ib.wrapper.requests.answering(ReqIdKey(101))


async def test_account_summary_uses_guarded_request_for_all_managed_accounts():
    fake = FakeBroker('multi_account')
    fake.accounts = ['DUSECRET', 'DUSECOND']
    fake.ib.accountSummaryAsync = lambda: pytest.fail('shared account-summary cache must not be used')

    rows = await fake.bridge.account_summary()

    assert [(row.account, row.value) for row in rows] == [
        ('DUSECRET', 'private'), ('DUSECOND', 'private'),
    ]
    assert ('DUSECRET', 'NetLiquidation', 'USD') not in fake.ib.wrapper.acctSummary
    assert ('DUSECOND', 'NetLiquidation', 'USD') not in fake.ib.wrapper.acctSummary


async def test_all_account_summary_rejects_unknown_owned_account():
    fake = FakeBroker('unknown_owned_account')
    fake.accounts = ['DUSECRET', 'DUSECOND']

    with pytest.raises(TradingConnectionError, match='unknown account'):
        await fake.bridge.observe_account_summary(account=None)


async def test_aggregate_all_rows_are_excluded_from_account_scoped_observation():
    fake = FakeBroker('aggregate_and_direct')

    rows, _ = await fake.bridge.observe_account_summary(account='DUSECRET')

    assert [(row.account, row.tag, row.value) for row in rows] == [
        ('DUSECRET', 'NetLiquidation', 'private'),
    ]


async def test_aggregate_only_observation_contains_no_unattributed_rows():
    fake = FakeBroker('aggregate_only')

    rows, _ = await fake.bridge.observe_account_summary(account='DUSECRET')

    assert rows == []


@pytest.mark.parametrize('malformed', ['missing_currency', 'invalid_request_id'])
async def test_decoder_rejects_partial_rows_even_when_end_arrives(malformed, caplog):
    fake = FakeBroker()
    decoder = fake.ib.client.decoder
    def request(req_id, group, tags):
        process_summary_frame(decoder, ['63', '1', str(req_id), 'DUSECRET', 'NetLiquidation', '1', 'USD'])
        bad = ['63', '1', str(req_id), 'DUSECRET', 'BuyingPower', 'PRIVATE_VALUE']
        if malformed == 'invalid_request_id':
            bad[2] = 'PRIVATE_INVALID_ID'
            bad.append('USD')
        process_summary_frame(decoder, bad)
        process_summary_frame(decoder, ['64', '1', str(req_id)])
    fake.ib.client.reqAccountSummary = request
    with pytest.raises(TradingConnectionError, match='failed or exceeded'):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    assert fake.cancelled == [101]
    assert 'PRIVATE_VALUE' not in caplog.text and 'PRIVATE_INVALID_ID' not in caplog.text


async def test_decoder_preserves_foreign_rows_and_discards_late_owned_rows():
    fake = FakeBroker()
    decoder = fake.ib.client.decoder
    def request(req_id, group, tags):
        process_summary_frame(decoder, ['63', '1', str(req_id + 1), 'DUOTHER', 'BuyingPower', '2', 'USD'])
        process_summary_frame(decoder, ['63', '1', str(req_id), 'DUSECRET', 'NetLiquidation', '1', 'USD'])
        process_summary_frame(decoder, ['64', '1', str(req_id)])
    fake.ib.client.reqAccountSummary = request
    rows, _ = await fake.bridge.observe_account_summary(account='DUSECRET')
    assert len(rows) == 1 and rows[0].value == '1'
    assert ('DUOTHER', 'BuyingPower', 'USD') in fake.ib.wrapper.acctSummary
    process_summary_frame(decoder, ['63', '1', '101', 'DUSECRET', 'BuyingPower', 'LATE'])
    assert ('DUSECRET', 'BuyingPower', 'USD') not in fake.ib.wrapper.acctSummary


async def test_malformed_foreign_summary_row_is_dropped_without_logging_account_value(caplog):
    from app.services.account_summary_observer import AccountSummaryObserver

    fake = FakeBroker()
    AccountSummaryObserver(fake.bridge)
    process_summary_frame(fake.ib.client.decoder,
        ['63', '1', '999', 'DUOTHER', 'NetLiquidation', 'PRIVATE_FOREIGN_ACCOUNT_VALUE']
    )

    assert 'PRIVATE_FOREIGN_ACCOUNT_VALUE' not in caplog.text
    assert fake.ib.wrapper.acctSummary == {}


async def test_decoder_handler_replacement_is_detected():
    fake = FakeBroker()
    from app.services.account_summary_observer import AccountSummaryObserver
    observer = AccountSummaryObserver(fake.bridge)
    entry = fake.ib.client.decoder._protoDispatch[63]
    fake.ib.client.decoder._protoDispatch[63] = type(entry)(entry.protoClass, lambda proto: None)
    with pytest.raises(TradingConnectionError, match='callbacks changed'):
        await observer.observe(account='DUSECRET')


@pytest.mark.parametrize('scenario', ['error', 'overflow', 'session_change', 'timeout'])
async def test_failures_never_return_an_observation(scenario):
    fake = FakeBroker(scenario)
    with pytest.raises(TradingConnectionError):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    assert fake.cancelled == ([] if scenario == 'session_change' else [101])
    fake.ib.wrapper.accountSummary(101, 'DUSECRET', 'NetLiquidation', 'late', 'USD')
    assert ('DUSECRET', 'NetLiquidation', 'USD') not in fake.ib.wrapper.acctSummary


async def test_account_binding_is_required_before_request():
    fake = FakeBroker()
    fake.accounts.append('DUOTHER')
    with pytest.raises(TradingValidationError):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    assert not fake.cancelled


async def test_account_summary_response_timeout_has_specific_safe_failure():
    fake = FakeBroker('timeout')

    with pytest.raises(TradingConnectionError, match='Broker account summary request timed out'):
        await fake.bridge.observe_account_summary(account='DUSECRET')

    assert fake.cancelled == [101]
    assert fake.ib.wrapper.requests.get(ReqIdKey(101)) is None
    fake.ib.wrapper.accountSummary(101, 'DUSECRET', 'NetLiquidation', 'late-private', 'USD')
    assert ('DUSECRET', 'NetLiquidation', 'USD') not in fake.ib.wrapper.acctSummary


async def test_cancellation_retains_tombstone_and_cancels_subscription():
    fake = FakeBroker('timeout')
    task = asyncio.create_task(fake.bridge.observe_account_summary(account='DUSECRET'))
    async with asyncio.timeout(1):
        while fake.next_id == 100:
            await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.cancelled == [101]
    fake.ib.wrapper.accountSummary(101, 'DUSECRET', 'NetLiquidation', 'late', 'USD')
    assert ('DUSECRET', 'NetLiquidation', 'USD') not in fake.ib.wrapper.acctSummary


async def test_failed_cancel_requires_reconnect():
    fake = FakeBroker('cancel_failure')
    with pytest.raises(TradingConnectionError, match='cancellation failed'):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    fake.scenario = 'normal'
    with pytest.raises(TradingConnectionError, match='reconnect'):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    fake.bridge._session_generation += 1
    rows, _ = await fake.bridge.observe_account_summary(account='DUSECRET')
    assert len(rows) == 1


async def test_owned_request_id_after_reconnect_is_quarantined():
    fake = FakeBroker()
    await fake.bridge.observe_account_summary(account='DUSECRET')
    fake.bridge._session_generation += 1
    foreign = fake.ib.wrapper.requests.open(ReqIdKey(101)).future
    process_summary_frame(fake.ib.client.decoder, ['63', '1', '101', 'DUSECRET', 'NetLiquidation', 'late-private', 'USD'])
    fake.ib.wrapper.accountSummaryEnd(101)
    assert ('DUSECRET', 'NetLiquidation', 'USD') not in fake.ib.wrapper.acctSummary
    assert not foreign.done() and fake.ib.wrapper.requests.get(ReqIdKey(101)).future is foreign
    fake.ib.wrapper.requests.cancel(ReqIdKey(101), 'test cleanup', sent=False)
    fake.next_id = 100
    rows, _ = await fake.bridge.observe_account_summary(account='DUSECRET')
    assert len(rows) == 1
    assert fake.cancelled == [101, 102]
    assert not fake.ib.wrapper.requests.answering(ReqIdKey(101))



async def test_foreign_request_id_is_never_overwritten_or_cancelled():
    fake = FakeBroker()
    foreign_future = asyncio.get_running_loop().create_future()
    replace_request(fake.ib.wrapper.requests, 101, foreign_future)
    rows, _ = await fake.bridge.observe_account_summary(account='DUSECRET')
    assert len(rows) == 1
    assert fake.ib.wrapper.requests.get(ReqIdKey(101)).future is foreign_future
    assert fake.cancelled == [102] and not foreign_future.done()
    fake.ib.wrapper.requests.cancel(ReqIdKey(101), 'test cleanup', sent=False)
    foreign_future.cancel()


async def test_rows_after_end_are_not_included_even_during_account_revalidation():
    fake = FakeBroker()
    calls = 0
    async def managed():
        nonlocal calls
        calls += 1
        if calls == 2:
            fake.ib.wrapper.accountSummary(101, 'DUSECRET', 'NetLiquidation', 'late-private', 'USD')
        return list(fake.accounts)
    fake.bridge.managed_accounts = managed
    rows, _ = await fake.bridge.observe_account_summary(account='DUSECRET')
    assert [row.value for row in rows] == ['private']


async def test_cancelled_request_retires_its_own_future():
    fake = FakeBroker('timeout')
    task = asyncio.create_task(fake.bridge.observe_account_summary(account='DUSECRET'))
    async with asyncio.timeout(1):
        while fake.next_id == 100:
            await asyncio.sleep(0)
    assert fake.ib.wrapper.requests.answering(ReqIdKey(101))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not fake.ib.wrapper.requests.get(ReqIdKey(101))


async def test_replaced_callback_hook_fails_closed():
    fake = FakeBroker()
    observer = fake.legacy_observer
    fake.ib.wrapper.accountSummaryEnd = lambda *_: None
    with pytest.raises(TradingConnectionError, match='callbacks changed'):
        await observer.observe('DUSECRET')
    assert not fake.cancelled


async def test_completion_never_finishes_a_replaced_foreign_future():
    fake = FakeBroker()
    foreign_future = asyncio.get_running_loop().create_future()
    def request(req_id, group, tags):
        replace_request(fake.ib.wrapper.requests, req_id, foreign_future)
        fake.ib.wrapper.accountSummaryEnd(req_id)
    fake.ib.client.reqAccountSummary = request
    with pytest.raises(TradingConnectionError):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    assert fake.ib.wrapper.requests.get(ReqIdKey(101)).future is foreign_future and not foreign_future.done()
    with pytest.raises(TradingConnectionError, match='reconnect'):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    fake.ib.wrapper.requests._reqs.pop(ReqIdKey(101))
    foreign_future.cancel()


async def test_late_owned_end_cannot_complete_a_new_foreign_future():
    fake = FakeBroker()
    await fake.bridge.observe_account_summary(account='DUSECRET')
    foreign_future = asyncio.get_running_loop().create_future()
    replace_request(fake.ib.wrapper.requests, 101, foreign_future)
    fake.ib.wrapper.accountSummaryEnd(101)
    assert not foreign_future.done() and fake.ib.wrapper.requests.get(ReqIdKey(101)).future is foreign_future
    fake.ib.wrapper.requests._reqs.pop(ReqIdKey(101))
    foreign_future.cancel()


async def test_error_during_account_revalidation_invalidates_observation():
    fake = FakeBroker()
    calls = 0
    async def managed():
        nonlocal calls
        calls += 1
        if calls == 2:
            fake.ib.errorEvent.emit(101, 999, 'private error', None)
        return list(fake.accounts)
    fake.bridge.managed_accounts = managed
    with pytest.raises(TradingConnectionError):
        await fake.bridge.observe_account_summary(account='DUSECRET')


@pytest.mark.parametrize('stage', ['connect', 'selection', 'revalidation'])
async def test_stalled_connection_or_identity_is_bounded_and_cleaned(stage):
    fake = FakeBroker()
    calls = 0
    cancelled = []
    async def hang():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)
    async def ensure():
        if stage == 'connect':
            await hang()
    async def managed():
        nonlocal calls
        calls += 1
        if (stage == 'selection' and calls == 1) or (stage == 'revalidation' and calls == 2):
            await hang()
        return list(fake.accounts)
    fake.bridge.ensure_connected = ensure
    fake.bridge.managed_accounts = managed
    async with asyncio.timeout(1):
        with pytest.raises(TradingConnectionError, match='timed out') as error:
            await fake.bridge.observe_account_summary(account='DUSECRET')
    assert 'DUSECRET' not in str(error.value) and cancelled == [True]
    assert fake.cancelled == ([101] if stage == 'revalidation' else [])
    assert not fake.ib.wrapper.requests.get(ReqIdKey(101))


async def test_callback_changed_during_account_selection_sends_no_request():
    fake = FakeBroker()
    async def managed():
        fake.ib.wrapper.accountSummaryEnd = lambda *_: None
        return list(fake.accounts)
    fake.bridge.managed_accounts = managed
    with pytest.raises(TradingConnectionError, match='callbacks changed'):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    assert fake.next_id == 100 and fake.cancelled == []


async def test_connection_failure_traceback_excludes_private_payload():
    import traceback
    fake = FakeBroker()
    async def failed(): raise RuntimeError('PRIVATE_BROKER_CANARY')
    fake.bridge.ensure_connected = failed
    with pytest.raises(TradingConnectionError) as captured:
        await fake.bridge.observe_account_summary(account='DUSECRET')
    assert 'PRIVATE_BROKER_CANARY' not in ''.join(traceback.format_exception(captured.value))
    assert captured.value.__cause__ is None and captured.value.__context__ is None


async def test_observation_queue_wait_is_bounded_without_releasing_foreign_lock():
    from app.services.account_summary_observer import AccountSummaryObserver
    fake = FakeBroker()
    observer = AccountSummaryObserver(fake.bridge)
    await observer.lock.acquire()
    try:
        async with asyncio.timeout(1):
            with pytest.raises(TradingConnectionError, match='queue timed out'):
                await observer.observe('DUSECRET')
        assert observer.lock.locked() and fake.next_id == 100
    finally:
        observer.lock.release()


@pytest.mark.parametrize('timeout', [0, -1, float('inf'), float('nan'), 301])
def test_invalid_broker_request_timeout_is_rejected_by_settings(timeout):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        Settings(env='test', ib_request_timeout_seconds=timeout)


@pytest.mark.parametrize('timeout', [0, -1, float('inf'), float('nan'), 301, 10**400, True, '30'])
async def test_unvalidated_timeout_cannot_disable_observation_deadline(timeout):
    fake = FakeBroker()
    fake.bridge._settings = fake.bridge._settings.model_copy(update={'ib_request_timeout_seconds': timeout})
    with pytest.raises(TradingConnectionError, match='Invalid account summary request timeout'):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    assert fake.next_id == 100 and fake.cancelled == []


async def test_unowned_account_callbacks_still_forward_after_reconnect():
    fake = FakeBroker()
    await fake.bridge.observe_account_summary(account='DUSECRET')
    fake.bridge._session_generation += 1
    fake.ib.wrapper.accountSummary(202, 'DUOTHER', 'NetLiquidation', 'new-unowned', 'USD')
    assert fake.ib.wrapper.acctSummary[('DUOTHER', 'NetLiquidation', 'USD')].value == 'new-unowned'
    rows, _ = await fake.bridge.observe_account_summary(account='DUSECRET')
    assert len(rows) == 1


async def test_broker_replacement_never_cancels_another_client_subscription():
    from ib_async import IB
    fake = FakeBroker()
    original_request = fake.request
    def request(*args):
        original_request(*args)
        fake.bridge._ib = IB()
    fake.ib.client.reqAccountSummary = request
    with pytest.raises(TradingConnectionError):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    assert fake.cancelled == []
