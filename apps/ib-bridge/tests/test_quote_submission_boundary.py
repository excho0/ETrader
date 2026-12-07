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
        return Contract(conId=10, secType='STK')
    monkeypatch.setattr(adapter, 'qualify_contract', qualification)
    now = datetime.now(UTC)
    with pytest.raises(TradingValidationError, match='expired before submission'):
        await broker.place_order(instrument_type=kind, symbol='AAPL', action='BUY', quantity=1, exchange='SMART',
                                 currency='USD', primary_exchange=None, order_type='MKT', limit_price=None,
                                 stop_price=None, time_in_force='DAY', expected_binding=(1, 'DU123'),
                                 expected_con_id=10, broker_reference='ETtest', market_quote_times=(now, now))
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


@pytest.fixture(autouse=True)
def isolated_guard_boundary(monkeypatch):
    # These tests exercise broker binding independently; guard enforcement is
    # covered by dedicated process and service integration tests.
    from app.services import execution_guard
    monkeypatch.setattr(execution_guard, "assert_owned", lambda: None)
    monkeypatch.setattr(execution_guard, "mark_effect_possible", lambda: None)
