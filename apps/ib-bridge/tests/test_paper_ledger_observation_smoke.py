import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from scripts.paper_ledger_observation_smoke import inspect_empty_paper


def settings(**updates):
    values = dict(env='test', ib_target_mode='paper', ib_read_only=True, ib_client_id=47988,
                  allow_paper_orders=False, allow_live_orders=False, enable_paper_margin_preview=False)
    values.update(updates)
    return Settings(**values)


class FakeClient:
    def __init__(self, *, accounts=('DU123',), rows=None):
        self.accounts, self.rows = list(accounts), list(rows or [])
        self.connected_mode, self._session_generation = 'paper', 1
        self.ib = object()
        self.connected = False
        self.disconnects = 0
        self.requests = 0

    async def connect(self): self.connected = True
    async def disconnect(self):
        self.connected = False
        self.disconnects += 1
    def is_connected(self): return self.connected
    async def managed_accounts(self): return list(self.accounts)
    async def account_summary(self):
        return [SimpleNamespace(account='DU123', tag='RealCurrency', currency='BASE', value='USD')]
    async def request_execution_snapshot(self, *, account):
        assert account == 'DU123'
        self.requests += 1
        return self.rows, True


def fill():
    contract = SimpleNamespace(conId=7, secType='STK', symbol='ABC', currency='USD', multiplier='')
    execution = SimpleNamespace(acctNumber='DU123', execId='fake.01', shares=1, price=10,
                                side='BOT', time=datetime.now(UTC), pendingPriceRevision=False)
    return SimpleNamespace(contract=contract, execution=execution)


async def test_empty_paper_path_is_temporary_redacted_and_non_authorizing(tmp_path):
    fake = FakeClient()
    result = await inspect_empty_paper(settings(), explicit_client_id='47988', client_factory=lambda _: fake,
                                       temporary_root=str(tmp_path))
    assert result['status'] == 'empty_path_verified' and result['rows'] == 0
    assert not result['history_complete'] and not result['reconciled'] and not result['authorizes_live_execution']
    assert fake.requests == 1 and fake.disconnects == 1 and not list(tmp_path.iterdir())
    assert 'DU123' not in json.dumps(result) and 'USD' not in json.dumps(result)


async def test_nonempty_observation_is_skipped_without_ledger_creation(tmp_path):
    fake = FakeClient(rows=[fill()])
    result = await inspect_empty_paper(settings(), explicit_client_id='47988', client_factory=lambda _: fake,
                                       temporary_root=str(tmp_path))
    assert result['status'] == 'skipped_nonempty' and not result['reconciled']
    assert fake.disconnects == 1 and not list(tmp_path.iterdir())


@pytest.mark.parametrize(('override','client_id'), [
    ({}, None), ({}, '0'), ({}, '47989'), ({'ib_target_mode':'live'}, '47988'),
    ({'ib_target_mode':'auto'}, '47988'), ({'ib_read_only':False}, '47988'),
    ({'allow_paper_orders':True}, '47988'), ({'allow_live_orders':True}, '47988'),
    ({'enable_paper_margin_preview':True}, '47988'),
])
async def test_unsafe_configuration_never_creates_a_broker_client(override, client_id):
    def forbidden(_): raise AssertionError('broker client must not be created')
    with pytest.raises(TradingValidationError):
        await inspect_empty_paper(settings(**override), explicit_client_id=client_id, client_factory=forbidden)


@pytest.mark.parametrize('accounts', [[], ['U123'], ['DU123','DU999']])
async def test_ambiguous_or_live_accounts_fail_and_disconnect(accounts):
    fake = FakeClient(accounts=accounts)
    with pytest.raises(TradingValidationError):
        await inspect_empty_paper(settings(), explicit_client_id='47988', client_factory=lambda _: fake)
    assert fake.requests == 0 and fake.disconnects == 1


async def test_account_change_during_summary_fails_before_execution_request():
    fake = FakeClient()
    async def summary():
        fake.accounts = ['DU123', 'DU999']
        return [SimpleNamespace(account='DU123', tag='RealCurrency', currency='BASE', value='USD')]
    fake.account_summary = summary
    with pytest.raises(TradingValidationError, match='session changed'):
        await inspect_empty_paper(settings(), explicit_client_id='47988', client_factory=lambda _: fake)
    assert fake.requests == 0 and fake.disconnects == 1


def test_cli_never_prints_raw_exception_or_account(monkeypatch, capsys):
    from scripts import paper_ledger_observation_smoke as smoke
    monkeypatch.setenv('IB_CLIENT_ID', '47988')
    monkeypatch.setattr(smoke, 'Settings', lambda: settings())
    monkeypatch.setattr(smoke.logging, 'disable', lambda *_: None)
    def fail(coro):
        coro.close()
        raise RuntimeError('DU123 credential-should-not-appear')
    monkeypatch.setattr(smoke.asyncio, 'run', fail)
    assert smoke.main() == 2
    output = capsys.readouterr().out
    assert 'DU123' not in output and 'credential-should-not-appear' not in output
    assert json.loads(output)['status'] == 'unavailable'
