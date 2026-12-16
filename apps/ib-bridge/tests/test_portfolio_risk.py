import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.trading import TradingService


def value(tag, value, currency, account="DU1"):
    return SimpleNamespace(tag=tag, value=str(value), currency=currency, account=account)


class RiskSession:
    _session_generation = 1
    def is_connected(self): return True
    async def managed_accounts(self): return ['DU1']
    async def account_summary(self): return []
    async def observe_account_summary(self, *, account):
        return await self.account_summary(), datetime.now(UTC)
    async def contract_details(self, contract):
        return SimpleNamespace(contract=contract, eventContract1='',
                               eventContractDescription1='', eventContractDescription2='')


@pytest.mark.parametrize('method', ['get_account_risk_snapshot', 'get_portfolio_risk_snapshot'])
@pytest.mark.parametrize('change', ['disconnect', 'reconnect', 'mutated_accounts'])
async def test_risk_observation_rechecks_session_after_final_account_read(method, change):
    shared = ['DU1']
    class Client(RiskSession):
        calls = 0
        connected = True
        def is_connected(self): return self.connected
        async def managed_accounts(self):
            self.calls += 1
            if self.calls == 2:
                if change == 'disconnect':
                    self.connected = False
                if change == 'reconnect':
                    self._session_generation += 1
                if change == 'mutated_accounts':
                    shared[:] = ['DU2']
            return shared
        async def positions(self): return []
        async def portfolio(self): return []
        async def account_summary(self): return []
        async def observe_account_summary(self, *, account): return [], datetime.now(UTC)
        async def open_trades(self): return []
    service = TradingService(Settings(env='test'))
    service._client = Client()
    with pytest.raises(TradingValidationError, match='session changed'):
        await getattr(service, method)()


@pytest.mark.parametrize('method', ['get_account_risk_snapshot', 'get_portfolio_risk_snapshot'])
async def test_risk_observation_rejects_reconnect_during_initial_account_read(method):
    class Client(RiskSession):
        def __init__(self):
            self._session_generation = 1
            self.account_summary_calls = 0

        async def managed_accounts(self):
            self._session_generation += 1
            return ['DU1']

        async def observe_account_summary(self, *, account):
            self.account_summary_calls += 1
            return [], datetime.now(UTC)

    client = Client()
    service = TradingService(Settings(env='test'))
    service._client = client
    with pytest.raises(TradingValidationError, match='changed during managed-account verification'):
        await getattr(service, method)()
    assert client.account_summary_calls == 0


@pytest.mark.asyncio
async def test_portfolio_uses_broker_value_and_live_quote_to_convert_to_base(monkeypatch):
    contract = SimpleNamespace(conId=42, symbol="INTC", currency="USD", secType="STK")
    position = SimpleNamespace(account="DU1", contract=contract, position=4, avgCost=124.75)
    portfolio = SimpleNamespace(account="DU1", contract=contract, position=4, marketPrice=55.295, marketValue=221.18)
    summary = [value("NetLiquidation", 3380574.43, "ILS"), value("ExchangeRate", 99, "USD", "All")]
    quote_available = True
    async def fx_quote(client, *, account, from_currency, to_currency):
        assert (account, from_currency, to_currency) == ("DU1", "USD", "ILS")
        if not quote_available:
            raise TradingValidationError("FX quote unavailable")
        now = datetime.now(UTC)
        return SimpleNamespace(session_generation=1, estimated_conversion_rate=3.4, con_id=84001,
                               bid_received_at=now, ask_received_at=now, inverse=False)
    monkeypatch.setattr("app.services.trading.observe_fx_quote", fx_quote)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self):
            pytest.fail("Portfolio FX conversion must not use the shared account-summary cache")
        async def observe_account_summary(self, *, account):
            assert account == "DU1"
            return summary, datetime.now(UTC)

    service = TradingService(Settings(env="test"))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()
    assert result.valuation_complete
    assert not result.broker_snapshot_verified
    assert result.base_currency == "ILS"
    assert result.items[0].estimated_notional == pytest.approx(221.18)
    assert result.items[0].estimated_notional_basis == 'broker_market_value'
    assert result.total_gross_notional == pytest.approx(221.18 * 3.4)
    assert result.items[0].concentration_percent == pytest.approx(221.18 * 3.4 / 3380574.43 * 100)
    assert result.items[0].fx_conversion_source == "live_paper_quote"
    assert result.items[0].fx_conversion_rate == pytest.approx(3.4)
    assert result.items[0].fx_conversion_contract_id == 84001
    assert result.items[0].fx_conversion_inverse is False

    portfolio.position = 3
    missing = await service.get_portfolio_risk_snapshot()
    assert not missing.valuation_complete
    assert missing.total_gross_notional is None
    assert missing.items[0].estimated_notional is None
    assert missing.warnings

    portfolio.position = 4
    quote_available = False
    missing_rate = await service.get_portfolio_risk_snapshot()
    assert missing_rate.items[0].estimated_notional == pytest.approx(221.18)
    assert missing_rate.items[0].concentration_percent is None
    assert missing_rate.total_gross_notional is None
    assert not missing_rate.valuation_complete
    assert missing_rate.items[0].notional_base_currency is None
    assert missing_rate.items[0].fx_conversion_rate is None
    assert any("live account-bound Paper FX quote is unavailable" in warning for warning in missing_rate.warnings)


@pytest.mark.asyncio
async def test_portfolio_risk_uses_request_scoped_summary_not_shared_cache():
    summary = [value("RealCurrency", "USD", "BASE"), value("NetLiquidation", 1000, "USD")]
    timestamp = datetime.now(UTC)

    class Client(RiskSession):
        async def observe_account_summary(self, *, account):
            assert account == "DU1"
            return summary, timestamp
        async def account_summary(self):
            pytest.fail("Shared account-summary cache must not be used for portfolio risk")
        async def positions(self): return []
        async def portfolio(self): return []

    service = TradingService(Settings(env="test"))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()

    assert result.summary_source == "request_scoped"
    assert result.summary_observed_at == timestamp
    assert result.broker_value_freshness_verified is False
    assert result.valuation_complete is True


@pytest.mark.asyncio
async def test_portfolio_risk_does_not_fall_back_when_correlated_summary_fails():
    class Client(RiskSession):
        async def observe_account_summary(self, *, account):
            raise TradingConnectionError("request-scoped summary failed")
        async def account_summary(self):
            pytest.fail("Failed request-scoped summary must not fall back to shared cache")
        async def positions(self): return []
        async def portfolio(self): return []

    service = TradingService(Settings(env="test"))
    service._client = Client()
    with pytest.raises(TradingConnectionError, match="request-scoped summary failed"):
        await service.get_portfolio_risk_snapshot()


@pytest.mark.asyncio
async def test_portfolio_risk_does_not_select_one_account_from_multi_account_session():
    class Client(RiskSession):
        async def managed_accounts(self): return ["DU1", "DU2"]
        async def observe_account_summary(self, *, account):
            pytest.fail("Multi-account summary must not be attributed to one account")
        async def account_summary(self):
            pytest.fail("Multi-account portfolio risk must not read the shared summary cache")
        async def positions(self): return []
        async def portfolio(self): return []

    service = TradingService(Settings(env="test"))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()

    assert result.account is None
    assert result.summary_source == "unavailable"
    assert result.valuation_complete is False
    assert result.total_gross_notional is None


@pytest.mark.asyncio
async def test_portfolio_risk_does_not_require_average_cost_for_broker_market_value():
    contract = SimpleNamespace(conId=42, symbol="INTC", currency="USD", secType="STK")
    position = SimpleNamespace(account="DU1", contract=contract, position=4, avgCost=None)
    portfolio = SimpleNamespace(account="DU1", contract=contract, position=4, marketPrice=55.295, marketValue=221.18)
    summary = [value("NetLiquidation", 1000, "USD")]

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return summary

    service = TradingService(Settings(env="test"))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()

    assert result.valuation_complete
    assert result.total_gross_notional == pytest.approx(221.18)
    assert result.items[0].average_cost is None
    assert result.items[0].broker_market_value == pytest.approx(221.18)


@pytest.mark.asyncio
async def test_portfolio_discrepancies_do_not_report_complete_valuation():
    contract = SimpleNamespace(conId=42, symbol='ABC', currency='USD', secType='STK')
    position = SimpleNamespace(account='DU1', contract=contract, position=4, avgCost=10)
    item = SimpleNamespace(account='DU1', contract=contract, position=4, marketPrice=11, marketValue=44)
    summary = [value('NetLiquidation', 1000, 'USD')]

    class Client(RiskSession):
        position_rows = []
        portfolio_rows = [item]
        async def positions(self): return self.position_rows
        async def portfolio(self): return self.portfolio_rows
        async def account_summary(self): return summary

    service = TradingService(Settings(env='test'))
    service._client = Client()
    extra_portfolio = await service.get_portfolio_risk_snapshot()
    assert not extra_portfolio.valuation_complete and extra_portfolio.total_gross_notional is None
    assert any('do not match' in warning for warning in extra_portfolio.warnings)

    service._client.position_rows = [position, position]
    duplicate = await service.get_portfolio_risk_snapshot()
    assert not duplicate.valuation_complete and duplicate.total_gross_notional is None
    assert any('Duplicate' in warning for warning in duplicate.warnings)

    service._client.position_rows = [position]
    service._client.portfolio_rows = [item, item]
    duplicate_portfolio = await service.get_portfolio_risk_snapshot()
    assert not duplicate_portfolio.valuation_complete and duplicate_portfolio.total_gross_notional is None

    service._client.portfolio_rows = [item]
    position.position = float('nan')
    invalid = await service.get_portfolio_risk_snapshot()
    assert not invalid.valuation_complete and invalid.total_gross_notional is None
    assert any('invalid quantity' in warning for warning in invalid.warnings)

    position.position = 4
    contract.conId = 0
    missing_id = await service.get_portfolio_risk_snapshot()
    assert not missing_id.valuation_complete and missing_id.total_gross_notional is None
    assert any('contract ID' in warning for warning in missing_id.warnings)

    contract.conId = 42
    item.account = ''
    missing_account = await service.get_portfolio_risk_snapshot()
    assert not missing_account.valuation_complete and missing_account.total_gross_notional is None
    assert any('account identity' in warning for warning in missing_account.warnings)
    item.account = '   '
    whitespace_account = await service.get_portfolio_risk_snapshot()
    assert not whitespace_account.valuation_complete and whitespace_account.total_gross_notional is None
    assert any('account identity' in warning for warning in whitespace_account.warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize('security_type', ['OPT', 'FUT', 'FOP', 'EVENT', 'BAG', 'CASH', 'FOREX', 'UNKNOWN'])
async def test_risk_snapshot_represents_other_products_with_product_specific_notional_rules(security_type):
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='USD', secType=security_type, multiplier='100')
    position = SimpleNamespace(account='DU1', contract=contract, position=2, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=2, marketPrice=11, marketValue=22)
    summary = [value('NetLiquidation', 1000, 'USD')]
    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return summary
    service = TradingService(Settings(env='test'))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()
    assert len(result.items) == 1
    item = result.items[0]
    if security_type in {'CASH', 'FOREX'}:
        assert item.instrument_type.value == 'forex'
    else:
        assert item.instrument_type is None
    assert item.sec_type == security_type and item.con_id == 42
    assert item.multiplier == '100'
    if security_type == 'FUT':
        assert item.estimated_notional == pytest.approx(2200)
        assert item.estimated_notional_basis == 'futures_mark_times_multiplier'
        assert item.notional_base_currency == pytest.approx(2200)
        assert result.valuation_complete and result.total_gross_notional == pytest.approx(2200)
    else:
        assert item.estimated_notional is None and item.notional_base_currency is None
        assert not result.valuation_complete and result.total_gross_notional is None
        assert any('not established' in warning for warning in result.warnings)
    assert item.broker_market_value == (None if security_type == 'BAG' else 22)


@pytest.mark.asyncio
@pytest.mark.parametrize(('sec_type', 'symbol', 'quantity', 'mark', 'market_value'), [
    ('IND', 'DAX', 2, 20000, 40000),
    ('CRYPTO', 'BTC', 0.25, 100000, 25000),
    ('FUND', 'VINIX', 12.5, 34, 425),
    ('BOND', '912828C57', 1000, 96.25, 962.5),
    ('CMDTY', 'XAUUSD', 2, 2000, 4000),
])
async def test_broker_valued_products_use_matched_market_value_and_live_fx(
        monkeypatch, sec_type, symbol, quantity, mark, market_value):
    contract = SimpleNamespace(conId=314, symbol=symbol, currency='USD', secType=sec_type)
    position = SimpleNamespace(account='DU1', contract=contract, position=quantity, avgCost=30)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=quantity,
                                marketPrice=mark, marketValue=market_value)
    summary = [value('NetLiquidation', 20000, 'ILS')]
    async def fx_quote(client, *, account, from_currency, to_currency):
        assert (account, from_currency, to_currency) == ('DU1', 'USD', 'ILS')
        now = datetime.now(UTC)
        return SimpleNamespace(session_generation=1, estimated_conversion_rate=3.5, con_id=84001,
                               bid_received_at=now, ask_received_at=now, inverse=False)
    monkeypatch.setattr('app.services.trading.observe_fx_quote', fx_quote)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def observe_account_summary(self, *, account):
            assert account == 'DU1'
            return summary, datetime.now(UTC)

    service = TradingService(Settings(env='test'))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.sec_type == sec_type
    assert item.estimated_mark_price == mark
    assert item.broker_market_value == market_value
    assert item.estimated_notional == market_value
    assert item.notional_base_currency == pytest.approx(market_value * 3.5)
    assert item.fx_conversion_source == 'live_paper_quote'
    assert result.total_gross_notional == pytest.approx(market_value * 3.5)
    assert result.valuation_complete
    assert not result.broker_value_freshness_verified
    assert not result.broker_snapshot_verified


@pytest.mark.asyncio
@pytest.mark.parametrize(('sec_type', 'quantity', 'right', 'strike', 'mark', 'scenario', 'estimate'), [
    ('OPT', 2, 'C', 50, 2.5, 'current_long_option_mark_value', 500),
    ('OPT', -3, 'P', 50, 2.5, 'short_put_strike_notional', 15000),
    ('OPT', -1, 'C', 50, 2.5, 'short_call_unbounded', None),
    ('FOP', 2, 'C', 50, 2.5, 'current_long_option_mark_value', 500),
    ('FOP', -1, 'C', 50, 2.5, 'short_futures_option_unbounded', None),
    ('FOP', -1, 'P', 50, 2.5, 'short_futures_option_unbounded', None),
    ('WAR', 2, 'C', 50, 2.5, 'current_long_warrant_mark_value', 500),
    ('WAR', -1, 'C', 50, 2.5, 'short_warrant_downside_unmodeled', None),
    ('IOPT', 2, 'C', 50, 2.5, 'current_long_iopt_market_value', 500),
    ('IOPT', -1, 'C', 50, 2.5, 'short_iopt_downside_unmodeled', None),
])
async def test_option_warrant_and_structured_product_risk_reports_conservative_scenarios(
        sec_type, quantity, right, strike, mark, scenario, estimate):
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='USD', secType=sec_type,
                               multiplier='100', right=right, strike=strike)
    position = SimpleNamespace(account='DU1', contract=contract, position=quantity, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=quantity,
                                marketPrice=mark, marketValue=quantity * mark * 100)
    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
    service = TradingService(Settings(env='test'))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.option_downside_scenario == scenario, result.warnings
    assert item.option_downside_estimate == estimate
    assert item.estimated_notional is None and item.notional_base_currency is None
    assert not result.valuation_complete and result.total_gross_notional is None


@pytest.mark.asyncio
@pytest.mark.parametrize('market_value', [None, -1, float('nan')])
async def test_long_iopt_requires_a_nonnegative_matched_broker_market_value(market_value):
    contract = SimpleNamespace(conId=42, symbol='STRUCTURED', currency='EUR', secType='IOPT')
    position = SimpleNamespace(account='DU1', contract=contract, position=2, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=2,
                                marketPrice=5, marketValue=market_value)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'EUR')]

    service = TradingService(Settings(env='test'))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.option_downside_scenario is None
    assert item.option_downside_estimate is None
    assert item.estimated_notional is None and item.notional_base_currency is None
    assert not result.valuation_complete and result.total_gross_notional is None
    assert any('IOPT market-value scenario is unavailable' in warning for warning in result.warnings)


@pytest.mark.parametrize(('event_fields', 'identity_overrides', 'scenario'), [
    ({'eventContract1': 'weather', 'eventContractDescription1': 'Above threshold',
      'eventContractDescription2': 'Will the temperature exceed the threshold?'}, {},
     'event_contract_payoff_unmodeled'),
    ({'eventContract1': '', 'eventContractDescription1': '', 'eventContractDescription2': ''},
     {'conId': 99}, 'short_put_payoff_unverified'),
    ({'eventContract1': None, 'eventContractDescription1': '', 'eventContractDescription2': ''}, {},
     'short_put_payoff_unverified'),
])
async def test_event_contract_or_unverified_short_put_metadata_has_no_numeric_scenario(
        event_fields, identity_overrides, scenario):
    contract = SimpleNamespace(conId=42, symbol='EVENT', currency='USD', secType='OPT',
                               multiplier='100', right='P', strike=50)
    position = SimpleNamespace(account='DU1', contract=contract, position=-1, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=-1,
                                marketPrice=2.5, marketValue=-250)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
        async def contract_details(self, requested):
            assert requested is contract
            identity = {'conId': 42, 'secType': 'OPT', 'currency': 'USD',
                        'right': 'P', 'strike': 50, 'multiplier': '100'}
            identity.update(identity_overrides)
            details_contract = SimpleNamespace(**identity)
            return SimpleNamespace(contract=details_contract, **event_fields)

    service = TradingService(Settings(env='test'))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.option_downside_scenario == scenario
    assert item.option_downside_estimate is None
    assert item.estimated_notional is None and item.notional_base_currency is None
    assert not result.valuation_complete and result.total_gross_notional is None


@pytest.mark.asyncio
@pytest.mark.parametrize(('sec_type', 'quantity', 'right'), [
    ('OPT', 1, 'C'), ('OPT', -1, 'C'), ('FOP', 1, 'P'), ('FOP', -1, 'C'),
])
async def test_event_metadata_suppresses_generic_option_scenarios_for_all_positions(sec_type, quantity, right):
    contract = SimpleNamespace(conId=42, symbol='EVENT', currency='USD', secType=sec_type,
                               multiplier='100', right=right, strike=50)
    position = SimpleNamespace(account='DU1', contract=contract, position=quantity, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=quantity,
                                marketPrice=2.5, marketValue=quantity * 250)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
        async def contract_details(self, requested):
            assert requested is contract
            return SimpleNamespace(
                contract=SimpleNamespace(conId=42, secType=sec_type, currency='USD', right=right,
                                         strike=50, multiplier='100'),
                eventContract1='temperature', eventContractDescription1='Above threshold',
                eventContractDescription2='Will the temperature exceed the threshold?',
            )

    service = TradingService(Settings(env='test'))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.option_downside_scenario == 'event_contract_payoff_unmodeled'
    assert item.option_downside_estimate is None
    assert item.estimated_notional is None and item.notional_base_currency is None


@pytest.mark.asyncio
@pytest.mark.parametrize(('sec_type', 'exchange', 'trading_class', 'payout', 'mark', 'market_value'), [
    ('OPT', 'FORECASTX', 'FF', 1, 0.4, 0.8),
    ('FOP', 'CME', 'ECNQ', 100, 40, 80),
    ('EC', 'CME', 'ECNQ', 100, 40, 80),
])
async def test_verified_long_event_contract_reports_only_bounded_current_mark_risk(
        sec_type, exchange, trading_class, payout, mark, market_value):
    contract = SimpleNamespace(conId=42, symbol='EVENT', currency='USD', secType=sec_type,
                               exchange=exchange, tradingClass=trading_class, multiplier='1',
                               right='C', strike=50)
    position = SimpleNamespace(account='DU1', contract=contract, position=2, avgCost=mark)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=2,
                                marketPrice=mark, marketValue=market_value)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
        async def contract_details(self, requested):
            assert requested is contract
            details_contract = SimpleNamespace(
                conId=42, secType=sec_type, currency='USD', exchange=exchange,
                tradingClass=trading_class, right='C', strike=50, multiplier='1',
            )
            return SimpleNamespace(
                contract=details_contract,
                eventContract1='', eventContractDescription1='', eventContractDescription2='',
            )

    service = TradingService(Settings(env='test'))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.option_downside_scenario == 'current_long_event_mark_value'
    assert item.option_downside_estimate == market_value
    assert item.currency == 'USD'
    assert item.estimated_notional is None and item.notional_base_currency is None
    assert not result.valuation_complete and result.total_gross_notional is None


@pytest.mark.asyncio
@pytest.mark.parametrize(('exchange', 'trading_class', 'quantity', 'mark', 'market_value'), [
    ('OTHER', 'UNKNOWN', 1, 0.4, 0.4),  # Unknown issuer has no documented payout bound.
    ('FORECASTX', 'FF', 1, 1.01, 0.8),  # Mark exceeds the ForecastEx payout.
    ('FORECASTX', 'FF', 1, 0.4, 0.3),  # Total broker value disagrees with unit mark and multiplier.
    ('FORECASTX', 'FF', 1, 0.4, 1.01),  # Broker position value exceeds the payout bound.
    ('FORECASTX', 'FF', -1, 0.4, -0.4),  # Short positions remain unsupported.
])
async def test_event_contract_mark_risk_fails_closed_on_unknown_or_inconsistent_values(
        exchange, trading_class, quantity, mark, market_value):
    contract = SimpleNamespace(conId=42, symbol='EVENT', currency='USD', secType='OPT',
                               exchange=exchange, tradingClass=trading_class, multiplier='1',
                               right='C', strike=50)
    position = SimpleNamespace(account='DU1', contract=contract, position=quantity, avgCost=mark)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=quantity,
                                marketPrice=mark, marketValue=market_value)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
        async def contract_details(self, requested):
            assert requested is contract
            return SimpleNamespace(
                contract=SimpleNamespace(
                    conId=42, secType='OPT', currency='USD', exchange=exchange,
                    tradingClass=trading_class, right='C', strike=50, multiplier='1',
                ),
                eventContract1='question', eventContractDescription1='', eventContractDescription2='',
            )

    service = TradingService(Settings(env='test'))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.option_downside_scenario == 'event_contract_payoff_unmodeled'
    assert item.option_downside_estimate is None
    assert item.estimated_notional is None and item.notional_base_currency is None
    assert not result.valuation_complete and result.total_gross_notional is None


@pytest.mark.asyncio
@pytest.mark.parametrize('sec_type', ['OPT', 'FOP'])
async def test_option_metadata_failure_suppresses_generic_long_mark_scenario(sec_type):
    contract = SimpleNamespace(conId=42, symbol='UNCLASSIFIED', currency='USD', secType=sec_type,
                               multiplier='100', right='C', strike=50)
    position = SimpleNamespace(account='DU1', contract=contract, position=1, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=1,
                                marketPrice=2.5, marketValue=250)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
        async def contract_details(self, _requested): return None

    service = TradingService(Settings(env='test'))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.option_downside_scenario == 'option_contract_classification_unverified'
    assert item.option_downside_estimate is None


@pytest.mark.asyncio
async def test_option_metadata_observation_is_bounded_and_unobserved_rows_get_no_scenario():
    positions = []
    portfolio = []
    for contract_id in range(1, 35):
        contract = SimpleNamespace(conId=contract_id, symbol=f'OPT{contract_id}', currency='USD',
                                   secType='OPT', multiplier='100', right='C', strike=50)
        positions.append(SimpleNamespace(account='DU1', contract=contract, position=1, avgCost=10))
        portfolio.append(SimpleNamespace(account='DU1', contract=contract, position=1,
                                         marketPrice=2.5, marketValue=250))

    class Client(RiskSession):
        details_calls = 0
        async def positions(self): return positions
        async def portfolio(self): return portfolio
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
        async def contract_details(self, contract):
            self.details_calls += 1
            return SimpleNamespace(
                contract=contract, eventContract1='', eventContractDescription1='',
                eventContractDescription2='',
            )

    service = TradingService(Settings(env='test'))
    client = Client()
    service._client = client
    result = await service.get_portfolio_risk_snapshot()

    assert client.details_calls == 32
    assert [item.option_downside_scenario for item in result.items[:32]] == [
        'current_long_option_mark_value'
    ] * 32
    assert [item.option_downside_scenario for item in result.items[32:]] == [
        'option_contract_classification_unverified'
    ] * 2
    assert any('metadata observation limit exceeded' in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_short_put_metadata_timeout_fails_closed_within_observation_deadline():
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='USD', secType='OPT',
                               multiplier='100', right='P', strike=50)
    position = SimpleNamespace(account='DU1', contract=contract, position=-1, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=-1,
                                marketPrice=2.5, marketValue=-250)
    cancelled = False

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
        async def contract_details(self, _requested):
            nonlocal cancelled
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                cancelled = True
                raise

    service = TradingService(Settings(env='test', ib_request_timeout_seconds=0.01))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.option_downside_scenario == 'short_put_payoff_unverified'
    assert item.option_downside_estimate is None
    assert not result.valuation_complete and result.total_gross_notional is None
    assert cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize(('attribute', 'invalid_value'), [('multiplier', '0'), ('strike', float('nan')), ('right', 'X')])
@pytest.mark.parametrize('sec_type', ['OPT', 'FOP'])
async def test_option_downside_scenario_fails_closed_on_invalid_contract_metadata(sec_type, attribute, invalid_value):
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='USD', secType=sec_type,
                               multiplier='100', right='P', strike=50)
    setattr(contract, attribute, invalid_value)
    position = SimpleNamespace(account='DU1', contract=contract, position=-1, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=-1, marketPrice=2, marketValue=-200)
    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
    service = TradingService(Settings(env='test'))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    if sec_type == 'FOP' and attribute == 'strike':
        assert result.items[0].option_downside_scenario == 'option_contract_classification_unverified'
    elif sec_type == 'OPT' and attribute == 'strike':
        assert result.items[0].option_downside_scenario == 'short_put_payoff_unverified'
    else:
        assert result.items[0].option_downside_scenario is None
    assert result.items[0].option_downside_estimate is None
    assert not result.valuation_complete and result.total_gross_notional is None


@pytest.mark.asyncio
@pytest.mark.parametrize('right', ['C', 'P'])
async def test_short_futures_option_without_verified_contract_metadata_has_no_scenario(right):
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='USD', secType='FOP',
                               multiplier='100', right=right, strike=float('nan'))
    position = SimpleNamespace(account='DU1', contract=contract, position=-1, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=-1,
                                marketPrice=2, marketValue=-200)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]

    service = TradingService(Settings(env='test'))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.option_downside_scenario == 'option_contract_classification_unverified'
    assert item.option_downside_estimate is None
    assert not result.valuation_complete and result.total_gross_notional is None


@pytest.mark.asyncio
@pytest.mark.parametrize(('quantity', 'multiplier', 'mark', 'sensitivity', 'notional'), [
    (2, '50', 100, 100, 10000),
    (-3, '12.5', 100, -37.5, 3750),
    (2, '5', -12, 10, 120),
    (-2, '5', 0, -10, 0),
])
async def test_futures_risk_reports_signed_sensitivity_and_marked_notional_proxy(quantity, multiplier, mark, sensitivity, notional):
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='USD', secType='FUT', multiplier=multiplier)
    position = SimpleNamespace(account='DU1', contract=contract, position=quantity, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=quantity,
                                marketPrice=mark, marketValue=0)
    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
    service = TradingService(Settings(env='test'))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.futures_pnl_per_price_point == sensitivity
    assert item.estimated_notional == pytest.approx(notional)
    assert item.estimated_notional_basis == 'futures_mark_times_multiplier'
    assert item.notional_base_currency == pytest.approx(notional)
    assert result.valuation_complete and result.total_gross_notional == pytest.approx(notional)


@pytest.mark.asyncio
async def test_futures_price_sensitivity_fails_closed_on_invalid_multiplier():
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='USD', secType='FUT', multiplier='NaN')
    position = SimpleNamespace(account='DU1', contract=contract, position=2, avgCost=10)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=2, marketPrice=100, marketValue=0)
    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
    service = TradingService(Settings(env='test'))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    assert result.items[0].futures_pnl_per_price_point is None
    assert result.items[0].estimated_notional is None
    assert result.items[0].estimated_notional_basis is None
    assert not result.valuation_complete and result.total_gross_notional is None


@pytest.mark.asyncio
async def test_futures_gross_notional_requires_a_unique_matching_broker_mark():
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='USD', secType='FUT', multiplier='50')
    position = SimpleNamespace(account='DU1', contract=contract, position=2, avgCost=10)
    unmarked = SimpleNamespace(account='DU1', contract=contract, position=2, marketPrice=None, marketValue=0)
    matching = SimpleNamespace(account='DU1', contract=contract, position=2, marketPrice=100, marketValue=0)

    class Client(RiskSession):
        rows = [unmarked]
        async def positions(self): return [position]
        async def portfolio(self): return self.rows
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]

    service = TradingService(Settings(env='test'))
    service._client = Client()

    missing_mark = await service.get_portfolio_risk_snapshot()
    assert missing_mark.items[0].estimated_notional is None
    assert missing_mark.items[0].estimated_notional_basis is None
    assert not missing_mark.valuation_complete
    assert any('uniquely matched broker mark' in warning for warning in missing_mark.warnings)

    Client.rows = [matching, matching]
    duplicate_row = await service.get_portfolio_risk_snapshot()
    assert duplicate_row.items[0].estimated_notional is None
    assert duplicate_row.items[0].estimated_notional_basis is None
    assert not duplicate_row.valuation_complete


@pytest.mark.asyncio
@pytest.mark.parametrize(('quantity', 'sensitivity'), [(2.5, 2.5), (-3, -3)])
async def test_cfd_risk_reports_signed_one_x_per_point_sensitivity(quantity, sensitivity):
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='EUR', secType='CFD', multiplier='1')
    position = SimpleNamespace(account='DU1', contract=contract, position=quantity, avgCost=100)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=quantity,
                                marketPrice=101, marketValue=quantity * 101)
    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'EUR')]
    service = TradingService(Settings(env='test'))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.cfd_pnl_per_price_point == sensitivity
    assert item.futures_pnl_per_price_point is None
    assert item.estimated_notional is None and item.notional_base_currency is None
    assert not result.valuation_complete and result.total_gross_notional is None


@pytest.mark.asyncio
@pytest.mark.parametrize('underlying_sec_type', ['STK', 'IND', 'FUT', 'CMDTY'])
async def test_cfd_gross_notional_requires_matching_non_fx_underlying_metadata(underlying_sec_type):
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='USD', secType='CFD', multiplier='1')
    position = SimpleNamespace(account='DU1', contract=contract, position=-2, avgCost=100)
    mark_price = -101 if underlying_sec_type == 'CMDTY' else 101
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=-2,
                                marketPrice=mark_price, marketValue=-2 * mark_price)
    summary = [value('NetLiquidation', 10000, 'USD')]

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return summary
        async def contract_details(self, requested):
            assert requested is contract
            return SimpleNamespace(contract=contract, underSecType=underlying_sec_type)

    service = TradingService(Settings(env='test'))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.underlying_sec_type == underlying_sec_type
    assert item.cfd_pnl_per_price_point == -2
    assert item.estimated_notional == pytest.approx(202)
    assert item.notional_base_currency == pytest.approx(202)
    assert result.total_gross_notional == pytest.approx(202)
    assert not result.broker_value_freshness_verified
    assert not result.broker_snapshot_verified


@pytest.mark.asyncio
async def test_fx_cfd_remains_unmodeled_when_cash_flow_currency_is_not_contract_currency():
    contract = SimpleNamespace(conId=42, symbol='EUR.USD', currency='EUR', secType='CFD', multiplier='1')
    position = SimpleNamespace(account='DU1', contract=contract, position=25000, avgCost=1.08)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=25000, marketPrice=1.09,
                                marketValue=27250)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'EUR')]
        async def contract_details(self, _requested):
            return SimpleNamespace(contract=contract, underSecType='CASH')

    service = TradingService(Settings(env='test'))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    item = result.items[0]
    assert item.underlying_sec_type == 'CASH'
    assert item.cfd_pnl_per_price_point == 25000
    assert item.estimated_notional is None and item.notional_base_currency is None
    assert result.total_gross_notional is None and not result.valuation_complete
    assert any('FX CFD' in warning for warning in result.warnings)
    assert not result.broker_value_freshness_verified
    assert not result.broker_snapshot_verified


@pytest.mark.asyncio
async def test_cfd_gross_notional_fails_closed_when_contract_details_do_not_match():
    contract = SimpleNamespace(conId=42, symbol='EXAMPLE', currency='USD', secType='CFD', multiplier='1')
    mismatched = SimpleNamespace(conId=43, symbol='OTHER', currency='USD', secType='CFD')
    position = SimpleNamespace(account='DU1', contract=contract, position=2, avgCost=100)
    portfolio = SimpleNamespace(account='DU1', contract=contract, position=2, marketPrice=101, marketValue=202)

    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [portfolio]
        async def account_summary(self): return [value('NetLiquidation', 10000, 'USD')]
        async def contract_details(self, _requested):
            return SimpleNamespace(contract=mismatched, underSecType='STK')

    service = TradingService(Settings(env='test'))
    service._client = Client()

    result = await service.get_portfolio_risk_snapshot()

    assert result.items[0].underlying_sec_type is None
    assert result.items[0].estimated_notional is None
    assert result.total_gross_notional is None and not result.valuation_complete
    assert any('matching CFD underlying metadata' in warning for warning in result.warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize('sec_type', ['STK', 'FUND', 'BOND'])
async def test_risk_snapshot_ignores_conflicting_cached_fx_but_rejects_wrong_currency_and_missing_security(monkeypatch, sec_type):
    contract = SimpleNamespace(conId=42, symbol='ABC', currency='USD', secType=sec_type)
    position = SimpleNamespace(account='DU1', contract=contract, position=4, avgCost=10)
    broker_contract = SimpleNamespace(conId=42, symbol='ABC', currency='USD', secType=sec_type)
    item = SimpleNamespace(account='DU1', contract=broker_contract, position=4, marketPrice=11, marketValue=44)
    summary = [value('NetLiquidation', 1000, 'ILS'), value('ExchangeRate', 3, 'USD', 'All'),
               value('ExchangeRate', 4, 'USD', 'All')]
    async def fx_quote(client, *, account, from_currency, to_currency):
        assert (account, from_currency, to_currency) == ('DU1', 'USD', 'ILS')
        now = datetime.now(UTC)
        return SimpleNamespace(session_generation=1, estimated_conversion_rate=3.5, con_id=84001,
                               bid_received_at=now, ask_received_at=now, inverse=False)
    monkeypatch.setattr('app.services.trading.observe_fx_quote', fx_quote)
    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [item]
        async def account_summary(self): return summary
    service = TradingService(Settings(env='test'))
    service._client = Client()
    duplicate = await service.get_portfolio_risk_snapshot()
    assert duplicate.valuation_complete and duplicate.total_gross_notional == pytest.approx(44 * 3.5)
    assert duplicate.items[0].fx_conversion_rate == pytest.approx(3.5)
    summary.pop()
    broker_contract.currency = 'EUR'
    wrong_currency = await service.get_portfolio_risk_snapshot()
    assert not wrong_currency.valuation_complete and wrong_currency.items[0].broker_market_value is None
    broker_contract.currency = 'USD'
    summary[:] = [value('RealCurrency', 'ILS', 'BASE'), value('ExchangeRate', 3, 'USD', 'All')]
    missing_equity = await service.get_portfolio_risk_snapshot()
    assert not missing_equity.valuation_complete and missing_equity.total_gross_notional is None
    assert any('net liquidation' in warning for warning in missing_equity.warnings)


@pytest.mark.asyncio
async def test_overflowing_concentration_is_never_reported_as_complete():
    contract = SimpleNamespace(conId=42, symbol='ABC', currency='USD', secType='STK')
    position = SimpleNamespace(account='DU1', contract=contract, position=1, avgCost=1)
    item = SimpleNamespace(account='DU1', contract=contract, position=1, marketPrice=1, marketValue=1e90)
    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return [item]
        async def account_summary(self): return [value('NetLiquidation', 1e-300, 'USD')]
    service = TradingService(Settings(env='test'))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()
    assert not result.valuation_complete and result.total_gross_notional is None
    assert result.items[0].concentration_percent is None
    assert any('finite' in warning for warning in result.warnings)


@pytest.mark.parametrize('defect', ['position_bool', 'portfolio_quantity_bool', 'position_id_bool',
                                    'portfolio_id_bool', 'portfolio_id_float', 'portfolio_id_sentinel',
                                    'average_cost_bool', 'market_price_bool', 'market_value_bool', 'zero_value',
                                    'duplicate_conflicting_row'])
async def test_ambiguous_portfolio_observations_do_not_claim_complete_valuation(defect):
    position_contract = SimpleNamespace(conId=1, symbol='ABC', currency='USD', secType='STK')
    portfolio_contract = SimpleNamespace(conId=1, symbol='ABC', currency='USD', secType='STK')
    position = SimpleNamespace(account='DU1', contract=position_contract, position=1, avgCost=10)
    item = SimpleNamespace(account='DU1', contract=portfolio_contract, position=1, marketPrice=10, marketValue=10)
    rows = [item]
    if defect == 'position_bool':
        position.position = True
    if defect == 'portfolio_quantity_bool':
        item.position = True
    if defect == 'position_id_bool':
        position_contract.conId = True
    if defect == 'portfolio_id_bool':
        portfolio_contract.conId = True
    if defect == 'portfolio_id_float':
        portfolio_contract.conId = 1.0
    if defect == 'portfolio_id_sentinel':
        portfolio_contract.conId = 2147483647
    if defect == 'average_cost_bool':
        position.avgCost = True
    if defect == 'market_price_bool':
        item.marketPrice = True
    if defect == 'market_value_bool':
        item.marketValue = True
    if defect == 'zero_value':
        item.marketValue = 0
    if defect == 'duplicate_conflicting_row':
        rows.append(SimpleNamespace(account='DU1', contract=portfolio_contract, position=2, marketPrice=10, marketValue=20))
    class Client(RiskSession):
        async def positions(self): return [position]
        async def portfolio(self): return rows
        async def account_summary(self): return [value('NetLiquidation', 1000, 'USD')]
    service = TradingService(Settings(env='test'))
    service._client = Client()
    result = await service.get_portfolio_risk_snapshot()
    assert not result.valuation_complete and result.total_gross_notional is None
    assert result.warnings and not result.broker_snapshot_verified
    if defect in {'portfolio_quantity_bool', 'position_id_bool', 'portfolio_id_bool', 'portfolio_id_float',
                  'portfolio_id_sentinel', 'market_value_bool', 'zero_value', 'duplicate_conflicting_row'}:
        assert result.items[0].estimated_notional is None
