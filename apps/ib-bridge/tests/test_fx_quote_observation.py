import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ib_async import Forex

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.risk.fx_quote_observation import observe_fx_quote


class Client:
    def __init__(self):
        self._settings = Settings(env='test', risk_quote_max_age_seconds=10)
        self._session_generation = 1
        self.connected_mode = 'paper'
        self.accounts = ['DU123']
        self.connected = True
        self.mode = 'live'
        self.ib = SimpleNamespace(qualifyContractsAsync=self.qualify)
        self.change_qualification = None
        self.change_ticker = None

    async def ensure_connected(self): pass
    def is_connected(self): return self.connected
    async def managed_accounts(self): return list(self.accounts)
    def ticker_data_mode(self, ticker): return self.mode

    async def qualify(self, contract):
        contract.conId = 123
        if self.change_qualification:
            return self.change_qualification(contract)
        return [contract]

    async def request_market_data(self, contract, *, market_data_type):
        assert market_data_type == 1
        now = datetime.now(UTC)
        ticker = SimpleNamespace(contract=contract, bid=1.1, ask=1.2,
            _etrader_bid_received_price=1.1, _etrader_ask_received_price=1.2,
            _etrader_bid_received_at=now, _etrader_ask_received_at=now)
        return self.change_ticker(ticker) if self.change_ticker else ticker


async def test_direct_and_inverse_quote_preserve_identity_and_do_not_authorize():
    client = Client()
    direct = await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')
    assert (direct.contract_base, direct.contract_quote, direct.con_id) == ('EUR', 'USD', 123)
    assert direct.estimated_conversion_rate == 1.2 and not direct.authorizes_execution
    assert 'DU123' not in repr(direct)
    inverse = await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD', inverse=True)
    assert (inverse.contract_base, inverse.contract_quote) == ('USD', 'EUR')
    assert inverse.estimated_conversion_rate == pytest.approx(1 / 1.1) and not inverse.authorizes_execution


@pytest.mark.parametrize('source,target', [('eur', 'USD'), ('EU', 'USD'), ('EUR', 'EUR'), ('EUR', 'US$'), ('EUR ', 'USD')])
async def test_invalid_currency_inputs_rejected(source, target):
    with pytest.raises(TradingValidationError):
        await observe_fx_quote(Client(), account='DU123', from_currency=source, to_currency=target)


@pytest.mark.parametrize('change', [lambda c: [], lambda c: [c, c], lambda c: [None],
                                    lambda c: [Forex('GBPUSD', exchange='IDEALPRO', conId=123)],
                                    lambda c: [Forex('EURUSD', exchange='SMART', conId=123)],
                                    lambda c: [Forex('EURUSD', exchange='IDEALPRO', conId=0)]])
async def test_ambiguous_or_wrong_qualified_contract_rejected(change):
    client = Client()
    client.change_qualification = change
    with pytest.raises(TradingValidationError):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')


@pytest.mark.parametrize('changes', [
    {'bid': 0}, {'ask': float('nan')}, {'bid': 1.3, '_etrader_bid_received_price': 1.3},
    {'_etrader_bid_received_price': 1.0}, {'_etrader_ask_received_at': None},
    {'_etrader_bid_received_at': datetime(2000, 1, 1, tzinfo=UTC)},
    {'_etrader_ask_received_at': datetime(2999, 1, 1, tzinfo=UTC)},
    {'_etrader_bid_received_at': datetime(2020, 1, 1)},
    {'contract': Forex('GBPUSD', exchange='IDEALPRO', conId=123)},
    {'contract': Forex('EURUSD', exchange='IDEALPRO', conId=456)},
])
async def test_invalid_quote_sides_and_mismatched_ticker_are_rejected(changes):
    client = Client()
    def change(ticker):
        for key, value in changes.items():
            setattr(ticker, key, value)
        return ticker
    client.change_ticker = change
    with pytest.raises(TradingValidationError):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')


async def test_delayed_feed_and_session_or_account_changes_fail_closed():
    client = Client()
    client.mode = 'delayed'
    with pytest.raises(TradingValidationError):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')
    client.mode = 'live'
    def reconnect(contract):
        client._session_generation += 1
        return [contract]
    client.change_qualification = reconnect
    with pytest.raises(TradingValidationError):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')
    client.change_qualification = None
    client.accounts = ['DU123', 'DU456']
    with pytest.raises(TradingValidationError):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')


async def test_timeout_during_qualification_is_bounded():
    client = Client()
    client._settings.ib_request_timeout_seconds = 0.01
    async def slow(_): await asyncio.sleep(1)
    client.ib.qualifyContractsAsync = slow
    with pytest.raises(TradingValidationError, match='timed out'):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')


async def test_paper_account_setting_and_session_are_enforced_after_market_request():
    client = Client()
    client._settings.ib_paper_account = 'DU999'
    with pytest.raises(TradingValidationError):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')
    client._settings.ib_paper_account = 'DU123'
    def reconnect(ticker):
        client._session_generation += 1
        return ticker
    client.change_ticker = reconnect
    with pytest.raises(TradingValidationError, match='session changed'):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')


async def test_timeout_during_market_request_is_bounded_and_cancels_task():
    client = Client()
    client._settings.ib_market_data_timeout_seconds = 0.01
    cancelled = []
    async def slow(*args, **kwargs):
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.append(True)
    client.request_market_data = slow
    with pytest.raises(TradingValidationError, match='timed out'):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')
    assert cancelled == [True]


async def test_request_scoped_market_data_errors_are_not_accepted_with_ticks():
    client = Client()
    def change(ticker):
        ticker._etrader_market_data_errors = [(354, 'not entitled')]
        return ticker
    client.change_ticker = change
    with pytest.raises(TradingValidationError, match='request was rejected'):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')


def test_probe_error_categories_are_specific_and_never_echo_messages():
    from scripts.paper_fx_quote_probe import safe_error_category

    assert safe_error_category(TradingValidationError('FX quote market data request was rejected')) == 'market_data_request_rejected'
    assert safe_error_category(TradingValidationError('A live FX quote feed was not received')) == 'live_feed_unavailable'
    assert safe_error_category(TradingValidationError('secret account DU123 quote 1.2345')) == 'paper_fx_observation_rejected'


@pytest.mark.parametrize('generation', [0, True, -1, None])
async def test_invalid_session_generation_is_rejected(generation):
    client = Client()
    client._session_generation = generation
    with pytest.raises(TradingValidationError, match='generation'):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')


@pytest.mark.parametrize('method', ['ensure_connected', 'managed_accounts'])
async def test_connection_and_account_waits_are_bounded(method):
    client = Client()
    client._settings.ib_request_timeout_seconds = 0.01
    async def slow(): await asyncio.sleep(1)
    setattr(client, method, slow)
    with pytest.raises(TradingValidationError, match='timed out'):
        await observe_fx_quote(client, account='DU123', from_currency='EUR', to_currency='USD')


async def test_redacted_paper_probe_disconnects_and_never_exposes_market_values():
    from scripts.paper_fx_quote_probe import inspect_paper_fx_quote
    client = Client()
    client._settings.ib_target_mode = 'paper'
    client._settings.ib_read_only = True
    client._settings.allow_paper_orders = False
    client._settings.allow_live_orders = False
    client._settings.ib_client_id = 47981
    disconnected = []
    async def connect(): pass
    async def disconnect(): disconnected.append(True)
    client.connect, client.disconnect = connect, disconnect
    result = await inspect_paper_fx_quote(client._settings, explicit_client_id='47981',
                                          from_currency='EUR', to_currency='USD', client_factory=lambda _: client)
    assert result['status'] == 'observed' and not result['authorizes_execution']
    assert 'DU123' not in repr(result) and '1.2' not in repr(result) and disconnected == [True]


async def test_redacted_paper_probe_refuses_live_settings_before_connection():
    from scripts.paper_fx_quote_probe import inspect_paper_fx_quote
    client = Client()
    client._settings.ib_target_mode = 'live'
    client._settings.ib_client_id = 47981
    created = []
    with pytest.raises(TradingValidationError):
        await inspect_paper_fx_quote(client._settings, explicit_client_id='47981', from_currency='EUR',
            to_currency='USD', client_factory=lambda _: created.append(True))
    assert created == []


def test_side_diagnostics_report_both_sides_without_values():
    from app.services.risk.fx_quote_observation import quote_side_diagnostics
    now = datetime.now(UTC)
    ticker = SimpleNamespace(bid=float('nan'), ask=1.2, _etrader_ask_received_price=1.2,
                             _etrader_ask_received_at=now)
    client = SimpleNamespace()
    assert quote_side_diagnostics(client, ticker, 10) == {'bid': 'missing_or_invalid_price', 'ask': 'valid'}
