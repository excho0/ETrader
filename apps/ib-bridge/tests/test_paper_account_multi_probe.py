import asyncio
import json

import pytest
from ib_async import IB

from app.core.config import Settings
from app.core.errors import TradingValidationError
from scripts.paper_account_multi_probe import MAX_ROWS, inspect_paper_account_multi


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
        self.ib.client.cancelAccountUpdatesMulti = self.cancelled.append
        self.ib.client.reqAccountUpdatesMulti = self.request

    async def connect(self): self.connected = True
    async def disconnect(self): self.connected = False
    def is_connected(self): return self.connected

    async def managed_accounts(self):
        self.account_calls += 1
        if self.account_calls > 1:
            if self.scenario == 'account_change':
                return ['DUOTHER']
            if self.scenario == 'reconnect':
                self._session_generation += 1
            if self.scenario == 'late':
                self.ib.wrapper.accountUpdateMulti(123, 'DUSECRET', '', 'CashBalance', 'LATE_SECRET', 'LATE_CURRENCY')
        return ['DUSECRET']

    def request(self, request_id, account, model, ledger_only):
        assert (request_id, account, model) == (123, 'DUSECRET', '')
        assert type(ledger_only) is bool
        if self.scenario in ('timeout', 'cancel'):
            return
        if self.scenario == 'error':
            self.ib.errorEvent.emit(request_id, 999, 'PRIVATE_ERROR', None)
        if self.scenario == 'unrelated':
            self.ib.wrapper.accountUpdateMulti(request_id + 1, 'DUOTHER', '', 'CashBalance', 'UNRELATED', 'EUR')
            self.ib.errorEvent.emit(request_id + 1, 999, 'UNRELATED_ERROR', None)
        count = MAX_ROWS + 1 if self.scenario == 'overflow' else 1
        for _ in range(count):
            self.ib.wrapper.accountUpdateMulti(request_id, 'DUSECRET', '', 'CashBalance', 'PRIVATE_BALANCE', 'PRIVATE_CURRENCY')
        if self.scenario == 'not_ready':
            self.ib.wrapper.accountUpdateMulti(request_id, 'DUSECRET', '', 'accountReady', 'false', '')
        self.ib.wrapper.accountUpdateMultiEnd(request_id)


def settings(**overrides):
    config = dict(env='test', ib_client_id=47984, ib_read_only=True,
                  allow_paper_orders=False, allow_live_orders=False,
                  enable_paper_margin_preview=False, ib_request_timeout_seconds=.02)
    config.update(overrides)
    return Settings(**config)


@pytest.mark.parametrize('ledger_only', [True, False])
async def test_account_scoped_counts_are_redacted_and_never_authorize(ledger_only):
    gateway = FakeGateway(settings())
    original = gateway.ib.wrapper.accountUpdateMulti
    result = await inspect_paper_account_multi(settings(), explicit_client_id='47984', ledger_only=ledger_only,
                                               client_factory=lambda _: gateway)
    assert result['account_scope_counts'] == {'selected': 1, 'aggregate': 0, 'other': 0}
    assert result['selected_model_counts'] == {'empty': 1, 'nonempty': 0}
    assert result['selected_per_currency_tag_counts']['CashBalance'] == 1
    assert result['coverage_verified'] is False and result['value_freshness_verified'] is False
    assert result['end_marker_seen'] is True
    assert not result['account_ready_key_seen'] and not result['not_ready_reported']
    assert result['authorizes_execution'] is False and result['ledger_only'] == ledger_only
    assert all(secret not in json.dumps(result) for secret in ('DUSECRET', 'PRIVATE_BALANCE', 'PRIVATE_CURRENCY'))
    assert gateway.cancelled == [123] and not gateway.connected
    assert gateway.ib.wrapper.accountUpdateMulti == original


@pytest.mark.parametrize('scenario', ['error', 'overflow', 'account_change', 'reconnect'])
async def test_failed_or_changed_observation_never_returns_success(scenario):
    gateway = FakeGateway(settings(), scenario=scenario)
    with pytest.raises(TradingValidationError):
        await inspect_paper_account_multi(settings(), explicit_client_id='47984', ledger_only=True,
                                          client_factory=lambda _: gateway)
    assert gateway.cancelled == [123] and not gateway.connected


async def test_unrelated_request_and_late_owned_callback_do_not_pollute_result():
    for scenario in ('unrelated', 'late'):
        gateway = FakeGateway(settings(), scenario=scenario)
        result = await inspect_paper_account_multi(settings(), explicit_client_id='47984', ledger_only=True,
                                                    client_factory=lambda _: gateway)
        assert result['row_count'] == 1 and result['account_scope_counts']['other'] == 0
        assert 'LATE_SECRET' not in json.dumps(result) and gateway.cancelled == [123]


async def test_not_ready_is_reported_without_inference_from_absence():
    gateway = FakeGateway(settings(), scenario='not_ready')
    result = await inspect_paper_account_multi(settings(), explicit_client_id='47984', ledger_only=False,
                                                client_factory=lambda _: gateway)
    assert result['account_ready_key_seen'] and result['not_ready_reported'] and result['authorizes_execution'] is False
    assert result['end_marker_seen'] is True


async def test_timeout_and_task_cancellation_cancel_and_disconnect():
    gateway = FakeGateway(settings(), scenario='timeout')
    with pytest.raises(asyncio.TimeoutError):
        await inspect_paper_account_multi(settings(), explicit_client_id='47984', ledger_only=True,
                                          client_factory=lambda _: gateway)
    assert gateway.cancelled == [123] and not gateway.connected
    gateway = FakeGateway(settings(), scenario='cancel')
    task = asyncio.create_task(inspect_paper_account_multi(settings(), explicit_client_id='47984', ledger_only=True,
                                                            client_factory=lambda _: gateway))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gateway.cancelled == [123] and not gateway.connected


@pytest.mark.parametrize('overrides', [dict(ib_target_mode='live'), dict(ib_read_only=False),
                                       dict(allow_paper_orders=True), dict(enable_paper_margin_preview=True)])
async def test_unsafe_settings_never_connect(overrides):
    with pytest.raises(TradingValidationError):
        await inspect_paper_account_multi(settings(**overrides), explicit_client_id='47984', ledger_only=True,
                                          client_factory=lambda _: pytest.fail('connected'))


async def test_disconnect_occurs_even_when_broker_cancellation_fails():
    gateway = FakeGateway(settings())
    def fail(_): raise RuntimeError('cancel failed')
    gateway.ib.client.cancelAccountUpdatesMulti = fail
    with pytest.raises(RuntimeError, match='cancel failed'):
        await inspect_paper_account_multi(settings(), explicit_client_id='47984', ledger_only=True,
                                          client_factory=lambda _: gateway)
    assert not gateway.connected


async def test_isolated_observer_probe_redacts_rows_and_disconnects():
    from app.services.account_multi_observer import AccountMultiObservation
    from datetime import UTC, datetime
    from ib_async import AccountValue
    from scripts.paper_account_multi_probe import inspect_paper_account_multi_observer

    gateway = FakeGateway(settings())
    async def observe(*, account, ledger_only):
        assert account == 'DUSECRET' and ledger_only
        return AccountMultiObservation(account=account, rows=(AccountValue(account, 'CashBalance', 'PRIVATE_BALANCE',
                                        'PRIVATE_CURRENCY', ''),), session_generation=1, observer_session_id='a' * 32, request_id=123, ledger_only=True,
                                       observed_at=datetime.now(UTC), account_ready_key_seen=False, end_marker_seen=True)
    gateway.observe_account_multi = observe
    result = await inspect_paper_account_multi_observer(settings(), explicit_client_id='47984', ledger_only=True,
                                                        client_factory=lambda _: gateway)
    assert result['source'] == 'isolated_observer' and result['row_count'] == 1
    assert not result['coverage_verified'] and not result['authorizes_execution']
    assert result['end_marker_seen'] is True
    assert all(secret not in json.dumps(result) for secret in ('DUSECRET', 'PRIVATE_BALANCE', 'PRIVATE_CURRENCY'))
    assert not gateway.connected
