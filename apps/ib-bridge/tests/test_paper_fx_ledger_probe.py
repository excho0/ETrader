import asyncio
import json

import pytest
from ib_async import IB

from app.core.config import Settings
from app.core.errors import TradingValidationError
from scripts.paper_fx_ledger_probe import MAX_ROWS, inspect_paper_fx_ledger


class FakeGateway:
    def __init__(self, settings, *, scenario='success'):
        self.ib = IB()
        self.connected_mode = 'paper'
        self._session_generation = 1
        self.connected = False
        self.cancelled = []
        self.scenario = scenario
        self.account_calls = 0
        self.ib.client.getReqId = lambda: 123
        self.ib.client.cancelAccountSummary = self.cancelled.append
        self.ib.client.reqAccountSummary = self.request

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    def is_connected(self):
        return self.connected

    async def managed_accounts(self):
        self.account_calls += 1
        if self.scenario == 'account_change' and self.account_calls > 1:
            return ['DUOTHER']
        return ['DUSECRET']

    def request(self, request_id, group, tags):
        assert (group, tags) == ('All', '$LEDGER:ALL')
        if self.scenario in ('timeout', 'cancel'):
            return
        if self.scenario == 'error':
            self.ib.errorEvent.emit(request_id, 999, 'private broker text', None)
        if self.scenario == 'unrelated':
            self.ib.wrapper.accountSummary(request_id + 1, 'DUOTHER', 'CashBalance', 'unrelated', 'EUR')
            self.ib.errorEvent.emit(request_id + 1, 999, 'unrelated error', None)
        if self.scenario == 'wrong_account':
            self.ib.wrapper.accountSummary(request_id, 'DUOTHER', 'CashBalance', 'PRIVATE_BALANCE', 'PRIVATE_CURRENCY')
            self.ib.wrapper.accountSummaryEnd(request_id)
            return
        count = MAX_ROWS + 1 if self.scenario == 'overflow' else 1
        for _ in range(count):
            self.ib.wrapper.accountSummary(request_id, 'All', 'CashBalance', 'PRIVATE_BALANCE', 'PRIVATE_CURRENCY')
        self.ib.wrapper.accountSummaryEnd(request_id)


def settings(**kwargs):
    values = dict(env='test', ib_client_id=47944, ib_read_only=True,
                  allow_paper_orders=False, allow_live_orders=False,
                  enable_paper_margin_preview=False, ib_request_timeout_seconds=.02)
    values.update(kwargs)
    return Settings(**values)


async def test_aggregate_rows_are_redacted_and_not_attributed():
    gateway = FakeGateway(settings())
    result = await inspect_paper_fx_ledger(settings(), explicit_client_id='47944', client_factory=lambda _: gateway)
    assert result['account_scope_counts'] == {'selected': 0, 'aggregate': 1, 'other': 0}
    assert result['per_currency_tag_counts']['CashBalance'] == 1
    assert result['account_attribution_verified'] is False and result['coverage_verified'] is False
    assert result['authorizes_execution'] is False
    serialized = json.dumps(result)
    assert all(secret not in serialized for secret in ('DUSECRET', 'PRIVATE_BALANCE', 'PRIVATE_CURRENCY'))
    assert gateway.cancelled == [123] and not gateway.connected


@pytest.mark.parametrize('scenario', ['error', 'overflow', 'account_change'])
async def test_ambiguous_or_failed_observation_does_not_return_success(scenario):
    gateway = FakeGateway(settings(), scenario=scenario)
    with pytest.raises(TradingValidationError):
        await inspect_paper_fx_ledger(settings(), explicit_client_id='47944', client_factory=lambda _: gateway)
    assert gateway.cancelled == [123] and not gateway.connected


async def test_timeout_cancels_subscription_and_disconnects():
    gateway = FakeGateway(settings(), scenario='timeout')
    with pytest.raises(asyncio.TimeoutError):
        await inspect_paper_fx_ledger(settings(), explicit_client_id='47944', client_factory=lambda _: gateway)
    assert gateway.cancelled == [123] and not gateway.connected


async def test_cancellation_cleans_up():
    gateway = FakeGateway(settings(), scenario='cancel')
    task = asyncio.create_task(inspect_paper_fx_ledger(settings(), explicit_client_id='47944', client_factory=lambda _: gateway))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gateway.cancelled == [123] and not gateway.connected


@pytest.mark.parametrize('overrides', [dict(ib_target_mode='live'), dict(ib_read_only=False),
                                       dict(allow_paper_orders=True), dict(enable_paper_margin_preview=True)])
async def test_unsafe_configuration_never_connects(overrides):
    cfg = settings(**overrides) if 'ib_read_only' not in overrides else Settings(env='test', ib_client_id=47944, **overrides)
    with pytest.raises(TradingValidationError):
        await inspect_paper_fx_ledger(cfg, explicit_client_id='47944', client_factory=lambda _: pytest.fail('connected'))


async def test_unrelated_request_callbacks_do_not_affect_probe():
    gateway = FakeGateway(settings(), scenario='unrelated')
    result = await inspect_paper_fx_ledger(settings(), explicit_client_id='47944', client_factory=lambda _: gateway)
    assert result['row_count'] == 1 and result['account_scope_counts']['other'] == 0
    assert gateway.cancelled == [123] and not gateway.connected


async def test_wrong_account_callback_is_counted_without_attribution_or_disclosure():
    gateway = FakeGateway(settings(), scenario='wrong_account')
    result = await inspect_paper_fx_ledger(settings(), explicit_client_id='47944', client_factory=lambda _: gateway)

    assert result['status'] == 'observed'
    assert result['account_scope_counts'] == {'selected': 0, 'aggregate': 0, 'other': 1}
    assert result['per_currency_tag_counts']['CashBalance'] == 1
    assert result['account_attribution_verified'] is False and result['coverage_verified'] is False
    assert result['authorizes_execution'] is False
    serialized = json.dumps(result)
    assert all(secret not in serialized for secret in ('DUOTHER', 'PRIVATE_BALANCE', 'PRIVATE_CURRENCY'))
    assert gateway.cancelled == [123] and not gateway.connected


async def test_disconnect_still_runs_when_cancel_fails():
    gateway = FakeGateway(settings())
    def failed_cancel(_):
        raise RuntimeError('cancel failed')
    gateway.ib.client.cancelAccountSummary = failed_cancel
    with pytest.raises(RuntimeError, match='cancel failed'):
        await inspect_paper_fx_ledger(settings(), explicit_client_id='47944', client_factory=lambda _: gateway)
    assert not gateway.connected
