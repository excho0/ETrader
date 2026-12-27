from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ib_async import AccountValue

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.account_multi_observer import AccountMultiObservation
from scripts.paper_cash_exposure_probe import inspect_cash


class Client:
    def __init__(self, settings):
        self.connected_mode = 'paper'
        self._session_generation = 1
        self.connected = False
        self.closed = False

    async def connect(self): self.connected = True
    async def disconnect(self): self.closed = True
    def is_connected(self): return self.connected
    async def managed_accounts(self): return ['DU123']
    async def observe_account_summary(self, *, account):
        return [SimpleNamespace(account=account, tag='RealCurrency', currency='BASE', value='ILS')], datetime.now(UTC)
    async def observe_account_multi(self, *, account, ledger_only):
        return AccountMultiObservation(account=account, rows=(AccountValue(account, 'CashBalance', '12', 'ILS', ''),),
            session_generation=1, observer_session_id='a'*32, request_id=1, ledger_only=ledger_only,
            observed_at=datetime.now(UTC), account_ready_key_seen=True, end_marker_seen=True)


async def test_probe_reports_counts_only_and_disconnects():
    client = Client(None)
    settings = Settings(env='test', ib_client_id=98, ib_target_mode='paper', ib_read_only=True,
                        allow_paper_orders=False, allow_live_orders=False)
    result = await inspect_cash(settings, explicit_client_id='98', client_factory=lambda _: client)
    assert result['currency_count'] == 1 and result['quote_count'] == 0
    assert not result['authorizes_execution'] and not result['completeness_verified']
    assert 'DU123' not in str(result) and client.closed


async def test_probe_refuses_enabled_execution():
    settings = Settings(env='test', ib_client_id=98, ib_target_mode='paper', ib_read_only=True,
                        allow_paper_orders=True, allow_live_orders=False)
    with pytest.raises(TradingValidationError):
        await inspect_cash(settings, explicit_client_id='98', client_factory=lambda _: pytest.fail('connected'))


async def test_probe_never_requests_quote_for_zero_balance(monkeypatch):
    class ZeroClient(Client):
        async def observe_account_multi(self, *, account, ledger_only):
            observation = await super().observe_account_multi(account=account, ledger_only=ledger_only)
            from dataclasses import replace
            return replace(observation, rows=observation.rows + (AccountValue(account, 'CashBalance', '0', 'USD', ''),))
    async def unexpected_quote(*args, **kwargs):
        pytest.fail('Zero cash does not require a conversion quote')
    monkeypatch.setattr('scripts.paper_cash_exposure_probe.observe_fx_quote', unexpected_quote)
    settings = Settings(env='test', ib_client_id=98, ib_target_mode='paper', ib_read_only=True,
                        allow_paper_orders=False, allow_live_orders=False)
    result = await inspect_cash(settings, explicit_client_id='98', client_factory=ZeroClient)
    assert result['currency_count'] == 2 and result['quote_count'] == 0
