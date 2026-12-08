import asyncio

import pytest

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.account_summary_observer import MAX_ROWS, TAGS
from app.services.ib_client import IBGatewayClient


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


@pytest.mark.parametrize('scenario', ['error', 'overflow', 'session_change', 'timeout'])
async def test_failures_never_return_an_observation(scenario):
    fake = FakeBroker(scenario)
    with pytest.raises(TradingConnectionError):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    assert fake.cancelled == [101]
    if scenario != 'session_change':
        fake.ib.wrapper.accountSummary(101, 'DUSECRET', 'NetLiquidation', 'late', 'USD')
        assert ('DUSECRET', 'NetLiquidation', 'USD') not in fake.ib.wrapper.acctSummary


async def test_account_binding_is_required_before_request():
    fake = FakeBroker()
    fake.accounts.append('DUOTHER')
    with pytest.raises(TradingValidationError):
        await fake.bridge.observe_account_summary(account='DUSECRET')
    assert not fake.cancelled


async def test_cancellation_retains_tombstone_and_cancels_subscription():
    fake = FakeBroker('timeout')
    task = asyncio.create_task(fake.bridge.observe_account_summary(account='DUSECRET'))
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


async def test_reused_request_id_after_reconnect_is_forwarded_to_regular_cache():
    fake = FakeBroker()
    await fake.bridge.observe_account_summary(account='DUSECRET')
    fake.bridge._session_generation += 1
    fake.ib.wrapper.accountSummary(101, 'DUSECRET', 'NetLiquidation', 'new-session', 'USD')
    assert fake.ib.wrapper.acctSummary[('DUSECRET', 'NetLiquidation', 'USD')].value == 'new-session'
