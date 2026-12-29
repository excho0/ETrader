import asyncio
from datetime import UTC, datetime

import pytest
from ib_async import Contract

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.core.instrument_types import InstrumentType
from app.services.ib_client import IBGatewayClient
from app.services.products.forex import ForexProductAdapter
from app.services.products.stocks import StockProductAdapter


@pytest.fixture(autouse=True)
def isolate_quote_boundary(monkeypatch):
    from app.services import execution_guard
    monkeypatch.setattr(execution_guard, 'assert_owned', lambda: None)
    monkeypatch.setattr(execution_guard, 'mark_effect_possible', lambda: None)


class FakeIB:
    def __init__(self):
        self.sent = []
    def isConnected(self): return True
    def managedAccounts(self): return ['DU123']
    def placeOrder(self, contract, order):
        self.sent.append((contract, order))
        return object()


def client():
    result = IBGatewayClient(Settings(env='test', ib_target_mode='paper', ib_paper_account='DU123',
                                      ib_read_only=False, allow_paper_orders=True, risk_quote_max_age_seconds=0.05))
    result._ib = FakeIB()
    result._connected_mode = 'paper'
    result._session_generation = 1
    return result


@pytest.mark.parametrize(('kind', 'adapter'), [(InstrumentType.STOCK, StockProductAdapter),
                                               (InstrumentType.FOREX, ForexProductAdapter)])
async def test_market_quote_expiring_during_qualification_prevents_broker_side_effect(monkeypatch, kind, adapter):
    broker = client()
    async def qualification(*_):
        await asyncio.sleep(0.07)
        return Contract(conId=10, secType='STK' if kind == InstrumentType.STOCK else 'CASH')
    monkeypatch.setattr(adapter, 'qualify_contract', qualification)
    now = datetime.now(UTC)
    with pytest.raises(TradingValidationError, match='expired before submission'):
        await broker.place_order(instrument_type=kind, symbol='AAPL', action='BUY', quantity=1, exchange='SMART',
                                 currency='USD', primary_exchange=None, order_type='MKT', limit_price=None,
                                 stop_price=None, time_in_force='DAY', expected_binding=(1, 'DU123'),
                                 expected_con_id=10, broker_reference='test-ref', market_quote_times=(now, now), account_observed_at=now)
    assert broker._ib.sent == []


@pytest.mark.parametrize('case', ['stale', 'future', 'wrong_session'])
def test_pending_fx_quote_requires_fresh_times_and_matching_generation(case):
    from datetime import timedelta
    from ib_async import Order
    from app.core.errors import PreSendFxObservationRejected
    broker = client()
    now = datetime.now(UTC)
    stamp = now - timedelta(seconds=1) if case == 'stale' else now + timedelta(seconds=1) if case == 'future' else now
    generation = 2 if case == 'wrong_session' else 1
    with pytest.raises(PreSendFxObservationRejected):
        broker._place_bound_paper_order(
            Contract(conId=10), Order(orderType='LMT'), (1, 'DU123'),
            fx_quote_times=((generation, stamp, stamp),),
        )
    assert broker._ib.sent == []


@pytest.mark.parametrize('kind_adapter', [(InstrumentType.STOCK, StockProductAdapter),
                                          (InstrumentType.FOREX, ForexProductAdapter)])
@pytest.mark.parametrize('bracket', [False, True])
async def test_pending_fx_quote_expiring_during_contract_qualification_prevents_send(monkeypatch, kind_adapter, bracket):
    from ib_async import Order
    kind, adapter = kind_adapter
    broker = client()
    broker._ib.bracketOrder = lambda **_kwargs: [Order(orderType='LMT'), Order(orderType='LMT'), Order(orderType='STP')]
    async def qualification(*_):
        await asyncio.sleep(0.07)
        return Contract(conId=10, secType='STK' if kind == InstrumentType.STOCK else 'CASH')
    monkeypatch.setattr(adapter, 'qualify_contract', qualification)
    now = datetime.now(UTC)
    with pytest.raises(TradingValidationError, match='FX quote expired'):
        common = dict(instrument_type=kind, symbol='AAPL', action='BUY', quantity=1, exchange='SMART',
                      currency='USD', primary_exchange=None, time_in_force='DAY', expected_binding=(1, 'DU123'),
                      expected_con_id=10, broker_reference='test-ref', account_observed_at=now,
                      fx_quote_times=((1, now, now),))
        if bracket:
            await broker.place_bracket_order(**common, entry_limit_price=1, take_profit_price=2, stop_loss_price=0.5)
        else:
            await broker.place_order(**common, order_type='LMT', limit_price=1, stop_price=None)
    assert broker._ib.sent == []


@pytest.mark.parametrize('times', [None, (None, None), (datetime(2000, 1, 1, tzinfo=UTC), datetime(2000, 1, 1, tzinfo=UTC)),
                                    (datetime(2999, 1, 1, tzinfo=UTC), datetime(2999, 1, 1, tzinfo=UTC)),
                                    (datetime(2020, 1, 1), datetime(2020, 1, 1))])
def test_missing_expired_future_or_naive_receipt_times_fail_closed(times):
    from ib_async import Order
    broker = client()
    with pytest.raises(TradingValidationError):
        broker._place_bound_paper_order(Contract(conId=10), Order(orderType='MKT'), (1, 'DU123'), market_quote_times=times)
    assert broker._ib.sent == []


def test_fresh_market_and_limit_orders_reach_fake_broker():
    from ib_async import Order
    broker = client()
    now = datetime.now(UTC)
    broker._place_bound_paper_order(Contract(conId=10), Order(orderType='MKT'), (1, 'DU123'), market_quote_times=(now, now))
    broker._place_bound_paper_order(Contract(conId=10), Order(orderType='LMT'), (1, 'DU123'))
    assert len(broker._ib.sent) == 2


def test_exception_from_entered_broker_call_is_not_treated_as_provably_unsent():
    from ib_async import Order
    from app.core.errors import PreSendQuoteRejected
    broker = client()
    def broker_failure(*_):
        raise PreSendQuoteRejected('unexpected broker error')
    broker._ib.placeOrder = broker_failure
    now = datetime.now(UTC)
    with pytest.raises(TradingValidationError, match='outcome is uncertain') as exc:
        broker._place_bound_paper_order(Contract(conId=10), Order(orderType='MKT'), (1, 'DU123'), market_quote_times=(now, now))
    assert not isinstance(exc.value, PreSendQuoteRejected)


@pytest.mark.parametrize(('kind', 'adapter'), [(InstrumentType.STOCK, StockProductAdapter),
                                               (InstrumentType.FOREX, ForexProductAdapter)])
@pytest.mark.parametrize('bracket', [False, True])
async def test_account_observation_expiring_during_qualification_blocks_first_leg(monkeypatch, kind, adapter, bracket):
    from ib_async import Order
    broker = client()
    broker._settings.risk_account_observation_max_age_seconds = 0.05
    broker._ib.bracketOrder = lambda **kwargs: [Order(orderType='LMT'), Order(orderType='LMT'), Order(orderType='STP')]
    async def qualification(*_):
        await asyncio.sleep(0.07)
        return Contract(conId=10, secType='STK' if kind == InstrumentType.STOCK else 'CASH')
    monkeypatch.setattr(adapter, 'qualify_contract', qualification)
    common = dict(instrument_type=kind, symbol='AAPL', action='BUY', quantity=1, exchange='SMART',
                  currency='USD', primary_exchange=None, time_in_force='DAY', expected_binding=(1, 'DU123'),
                  expected_con_id=10, broker_reference='test-ref', account_observed_at=datetime.now(UTC))
    with pytest.raises(TradingValidationError, match='Account observation is stale'):
        if bracket:
            await broker.place_bracket_order(**common, entry_limit_price=1, take_profit_price=2, stop_loss_price=0.5)
        else:
            await broker.place_order(**common, order_type='LMT', limit_price=1, stop_price=None)
    assert broker._ib.sent == []


@pytest.mark.parametrize('stamp', [None, datetime(2020, 1, 1), datetime(2000, 1, 1, tzinfo=UTC),
                                   datetime(2999, 1, 1, tzinfo=UTC)])
def test_missing_naive_old_or_future_account_receipt_time_rejects_before_side_effect(stamp):
    from ib_async import Order
    broker = client()
    with pytest.raises(TradingValidationError):
        broker._place_bound_paper_order(Contract(conId=10), Order(orderType='LMT'), (1, 'DU123'),
                                        account_observed_at=stamp, require_account_observation=True)
    assert broker._ib.sent == []


def test_account_deadline_exception_raised_by_entered_broker_call_is_uncertain():
    from ib_async import Order
    from app.core.errors import PreSendAccountObservationRejected
    broker = client()
    def fail(*_):
        raise PreSendAccountObservationRejected('unexpected exception after entering broker call')
    broker._ib.placeOrder = fail
    with pytest.raises(TradingValidationError, match='outcome is uncertain') as error:
        broker._place_bound_paper_order(Contract(conId=10), Order(orderType='LMT'), (1, 'DU123'),
                                        account_observed_at=datetime.now(UTC), require_account_observation=True)
    assert not isinstance(error.value, PreSendAccountObservationRejected)


def test_account_deadline_is_rechecked_after_guard_persistence(monkeypatch):
    from ib_async import Order
    from app.services import execution_guard
    from app.services.risk import account_observation_deadline
    broker = client()
    checked = []
    def check(*_):
        checked.append(True)
        if len(checked) == 2:
            from app.core.errors import PreSendAccountObservationRejected
            raise PreSendAccountObservationRejected('expired while persisting guard')
    monkeypatch.setattr(account_observation_deadline, 'require_recent_account_observation', check)
    marked = []
    monkeypatch.setattr(execution_guard, 'mark_effect_possible', lambda: marked.append(True))
    with pytest.raises(TradingValidationError, match='expired while persisting guard'):
        broker._place_bound_paper_order(Contract(conId=10), Order(orderType='LMT'), (1, 'DU123'),
                                        account_observed_at=datetime.now(UTC), require_account_observation=True)
    assert len(checked) == 2 and marked == [True] and broker._ib.sent == []


def test_quote_is_rechecked_after_guard_persistence(monkeypatch):
    from datetime import timedelta
    from ib_async import Order
    from app.core.errors import PreSendQuoteRejected
    from app.services import execution_guard, ib_client
    broker = client()
    start = datetime(2026, 12, 8, 12, tzinfo=UTC)
    class Clock(datetime):
        current = start
        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)
    monkeypatch.setattr(ib_client, 'datetime', Clock)
    def slow_persistence():
        Clock.current = start + timedelta(seconds=1)
    monkeypatch.setattr(execution_guard, 'mark_effect_possible', slow_persistence)
    with pytest.raises(PreSendQuoteRejected, match='expired before submission'):
        broker._place_bound_paper_order(Contract(conId=10), Order(orderType='MKT'), (1, 'DU123'),
                                        market_quote_times=(start, start))
    assert broker._ib.sent == []


def test_pending_fx_quote_is_rechecked_after_guard_persistence(monkeypatch):
    from datetime import timedelta
    from ib_async import Order
    from app.core.errors import PreSendFxObservationRejected
    from app.services import execution_guard, ib_client
    broker = client()
    start = datetime(2026, 12, 8, 12, tzinfo=UTC)
    class Clock(datetime):
        current = start
        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is not None else cls.current.replace(tzinfo=None)
    monkeypatch.setattr(ib_client, 'datetime', Clock)
    marked = []
    def slow_persistence():
        marked.append(True)
        Clock.current = start + timedelta(seconds=1)
    monkeypatch.setattr(execution_guard, 'mark_effect_possible', slow_persistence)
    with pytest.raises(PreSendFxObservationRejected, match='expired before submission'):
        broker._place_bound_paper_order(Contract(conId=10), Order(orderType='LMT'), (1, 'DU123'),
                                        fx_quote_times=((1, start, start),))
    assert marked == [True] and broker._ib.sent == []


@pytest.mark.parametrize('change', ['object', 'generation', 'account'])
def test_changed_broker_binding_after_guard_persistence_blocks_send(monkeypatch, change):
    from ib_async import Order
    from app.services import execution_guard
    broker = client()
    original = broker._ib
    replacement = FakeIB()
    def change_during_persistence():
        if change == 'object':
            broker._ib = replacement
        elif change == 'generation':
            broker._session_generation += 1
        else:
            original.managedAccounts = lambda: ['DU999']
    monkeypatch.setattr(execution_guard, 'mark_effect_possible', change_during_persistence)
    with pytest.raises(TradingValidationError):
        broker._place_bound_paper_order(Contract(conId=10), Order(orderType='LMT'), (1, 'DU123'))
    assert original.sent == [] and replacement.sent == []


@pytest.fixture(autouse=True)
def allow_isolated_fake_broker_boundary(monkeypatch):
    # These tests exercise downstream mechanics with fake brokers only.
    from app.services.risk import account_value_execution_gate
    monkeypatch.setattr(account_value_execution_gate, "require_verified_account_values", lambda: None)
