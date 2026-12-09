import json

import pytest
from ib_async import IB

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.account_multi_observer import AccountMultiObserver
from scripts.paper_account_multi_probe import compare_paper_account_multi_modes


class Gateway:
    def __init__(self, settings, *, scenario='success'):
        self._settings = settings
        self._session_generation = 1
        self.connected_mode = 'paper'
        self.connected = False
        self.scenario = scenario
        self.account_calls = 0
        self.cancelled = []
        self.next_id = 120
        self._account_multi_observer = None
        self.ib = IB()
        self.ib.client.getReqId = self.get_id
        self.ib.client.reqAccountUpdatesMulti = self.request
        self.ib.client.cancelAccountUpdatesMulti = self.cancelled.append

    def get_id(self):
        self.next_id += 1
        return self.next_id

    async def connect(self): self.connected = True
    async def disconnect(self): self.connected = False
    async def ensure_connected(self): pass
    def is_connected(self): return self.connected

    async def managed_accounts(self):
        self.account_calls += 1
        if self.scenario == 'account_change' and self.account_calls >= 6:
            return ['DUOTHER']
        if self.scenario == 'client_replaced' and self.account_calls >= 6:
            self.ib = IB()
        return ['DUSECRET']

    async def observe_account_multi(self, *, account, ledger_only):
        if self._account_multi_observer is None:
            self._account_multi_observer = AccountMultiObserver(self)
        return await self._account_multi_observer.observe(account=account, ledger_only=ledger_only)

    def request(self, request_id, account, model, ledger_only):
        assert account == 'DUSECRET' and model == ''
        value = '1.00' if ledger_only else ('2' if self.scenario == 'different' else '1.0')
        self.ib.wrapper.accountUpdateMulti(request_id, account, model, 'CashBalance', value, 'EUR')
        self.ib.wrapper.accountUpdateMultiEnd(request_id)


def settings(**overrides):
    values = dict(env='test', ib_client_id=47991, ib_read_only=True,
                  allow_paper_orders=False, allow_live_orders=False,
                  enable_paper_margin_preview=False, ib_request_timeout_seconds=.05)
    values.update(overrides)
    return Settings(**values)


@pytest.mark.parametrize(('scenario', 'expected'), [('success', 'matched'), ('different', 'different')])
async def test_probe_compares_redacted_values_in_same_disposable_session(scenario, expected):
    client = Gateway(settings(), scenario=scenario)
    result = await compare_paper_account_multi_modes(settings(), explicit_client_id='47991', client_factory=lambda _: client)
    assert result['counts_by_tag']['CashBalance'][expected] == 1
    assert not result['coverage_verified'] and not result['value_freshness_verified']
    assert not result['independently_corroborated'] and not result['authorizes_execution']
    assert all(secret not in json.dumps(result) for secret in ('DUSECRET', 'EUR', '1.00'))
    assert client.cancelled == [121, 122] and not client.connected and not client.ib.wrapper.accountValues


@pytest.mark.parametrize('scenario', ['account_change', 'client_replaced'])
async def test_account_change_after_both_requests_refuses_to_report_comparison(scenario):
    client = Gateway(settings(), scenario=scenario)
    with pytest.raises(TradingValidationError, match='session changed'):
        await compare_paper_account_multi_modes(settings(), explicit_client_id='47991', client_factory=lambda _: client)
    assert client.cancelled == [121, 122] and not client.connected


async def test_unsafe_configuration_never_connects():
    with pytest.raises(TradingValidationError):
        await compare_paper_account_multi_modes(settings(ib_target_mode='live'), explicit_client_id='47991',
                                                client_factory=lambda _: pytest.fail('connected'))
