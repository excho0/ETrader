from decimal import Decimal
import threading

import pytest
from ib_async import Contract, IB, Order, OrderState
from ib_async.order import PriceCondition
from ib_async._requests import SingletonKey

from app.services import startup_sync_guard
from app.services.startup_sync_guard import guard_startup_sync


def dispatch_proto(decoder, message_id, **values):
    proto = decoder._protoDispatch[message_id].protoClass()
    for name, value in values.items():
        setattr(proto, name, value)
    decoder.processProtoBuf(message_id, proto.SerializeToString())


def test_position_callback_limit_fails_before_retaining_overflow(monkeypatch):
    broker = IB()
    monkeypatch.setitem(startup_sync_guard._STARTUP_CALLBACK_LIMITS, 'position', 1)
    first = Contract(conId=101, symbol='AAA')
    overflow = Contract(conId=102, symbol='BBB')

    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            broker.wrapper.position('DU1', first, 1, 10)
            broker.wrapper.position('DU1', overflow, 1, 20)
            broker.connectedEvent.emit()

    assert [item.contract.conId for item in broker.wrapper.positions['DU1'].values()] == [101]


def test_configured_position_budget_bounds_a_startup_burst_before_retaining_overflow():
    broker = IB()
    limit = startup_sync_guard._STARTUP_CALLBACK_LIMITS['position']

    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            for con_id in range(1, limit + 2):
                broker.wrapper.position('DU1', Contract(conId=con_id), 1, 10)
            broker.connectedEvent.emit()

    retained = broker.wrapper.positions['DU1']
    assert len(retained) == limit
    assert limit in retained
    assert limit + 1 not in retained


def test_pinned_decoder_retains_exactly_the_configured_position_budget():
    """Exercise a production-sized callback burst through ib_async's real decoder."""
    broker = IB()
    decoder = broker.client.decoder
    limit = startup_sync_guard._STARTUP_CALLBACK_LIMITS['position']
    retained_before_overflow = []

    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            for con_id in range(1, limit + 2):
                proto = decoder._protoDispatch[61].protoClass()
                proto.account = 'DU1'
                proto.contract.conId = con_id
                proto.contract.symbol = f'SYM{con_id}'
                proto.contract.secType = 'STK'
                proto.contract.currency = 'USD'
                proto.position = '1'
                proto.avgCost = 10
                decoder.processProtoBuf(61, proto.SerializeToString())
                if con_id == limit:
                    retained_before_overflow.append(len(broker.wrapper.positions['DU1']))
            broker.connectedEvent.emit()

    retained = broker.wrapper.positions['DU1']
    assert retained_before_overflow == [limit]
    assert len(retained) == limit
    assert min(retained) == 1
    assert max(retained) == limit
    assert limit + 1 not in retained


def test_concurrent_position_callbacks_cannot_overrun_the_startup_budget(monkeypatch):
    broker = IB()
    monkeypatch.setitem(startup_sync_guard._STARTUP_CALLBACK_LIMITS, 'position', 1)
    barrier = threading.Barrier(2)
    original_is_bounded = startup_sync_guard._record_is_bounded

    def synchronize_preflight(values):
        barrier.wait(timeout=2)
        return original_is_bounded(values)

    monkeypatch.setattr(startup_sync_guard, '_record_is_bounded', synchronize_preflight)
    errors = []

    def send_position(con_id):
        try:
            broker.wrapper.position('DU1', Contract(conId=con_id), 1, 10)
        except BaseException as exc:
            errors.append(exc)

    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            callbacks = [threading.Thread(target=send_position, args=(con_id,))
                         for con_id in (101, 102)]
            for callback in callbacks:
                callback.start()
            for callback in callbacks:
                callback.join(timeout=3)
                assert not callback.is_alive()
            broker.connectedEvent.emit()

    retained = broker.wrapper.positions['DU1']
    assert len(retained) == 1
    assert sum(con_id in retained for con_id in (101, 102)) == 1
    assert not errors


def test_decoder_dispatch_uses_startup_callback_limit(monkeypatch):
    broker = IB()
    monkeypatch.setitem(startup_sync_guard._STARTUP_CALLBACK_LIMITS, 'position', 1)
    decoder = broker.client.decoder
    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            for con_id, symbol in ((101, 'AAA'), (102, 'BBB')):
                proto = decoder._protoDispatch[61].protoClass()
                proto.account = 'DU1'
                proto.contract.conId = con_id
                proto.contract.symbol = symbol
                proto.contract.secType = 'STK'
                proto.contract.currency = 'USD'
                proto.position = '1'
                proto.avgCost = 10
                decoder.processProtoBuf(61, proto.SerializeToString())
            broker.connectedEvent.emit()

    assert [item.contract.conId for item in broker.wrapper.positions['DU1'].values()] == [101]
    assert [item.contract.conId for item in broker.wrapper.positions['DU1'].values()] == [101]


def test_malformed_decoder_frame_fails_startup_without_logging_payload(caplog):
    broker = IB()
    decoder = broker.client.decoder
    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            decoder.processProtoBuf(61, b'PRIVATE_ACCOUNT_FRAME')
            broker.connectedEvent.emit()

    assert 'PRIVATE_ACCOUNT_FRAME' not in caplog.text


def test_malformed_completed_order_frame_fails_startup_without_logging_payload(caplog):
    broker = IB()
    decoder = broker.client.decoder
    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            decoder.processProtoBuf(101, b'PRIVATE_ORDER_FRAME')
            broker.connectedEvent.emit()

    assert 'PRIVATE_ORDER_FRAME' not in caplog.text
    assert not broker.wrapper.trades


def test_malformed_managed_accounts_frame_fails_startup_without_logging_payload(caplog):
    broker = IB()
    decoder = broker.client.decoder

    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            decoder.processProtoBuf(15, b'PRIVATE_MANAGED_ACCOUNTS_FRAME')
            broker.connectedEvent.emit()

    assert 'Error for managedAccounts' not in caplog.text
    assert not broker.managedAccounts()


def test_single_managed_accounts_callback_is_preserved():
    broker = IB()
    decoder = broker.client.decoder
    events = []
    broker.connectedEvent.connect(lambda: events.append(True), keep_ref=True)

    with guard_startup_sync(broker):
        dispatch_proto(decoder, 15, accountsList='DU123,DU456')
        broker.connectedEvent.emit()

    assert broker.managedAccounts() == ['DU123', 'DU456']
    assert events == [True]


def test_repeated_managed_accounts_callback_fails_startup():
    broker = IB()
    decoder = broker.client.decoder

    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            dispatch_proto(decoder, 15, accountsList='DU123')
            dispatch_proto(decoder, 15, accountsList='DU456')
            broker.connectedEvent.emit()

    assert broker.managedAccounts() == ['DU123']


def test_oversized_wire_record_is_rejected_before_decoder_parsing(monkeypatch):
    broker = IB()
    monkeypatch.setattr(startup_sync_guard, '_MAX_STARTUP_RECORD_CHARS', 32)
    decoder = broker.client.decoder
    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            proto = decoder._protoDispatch[61].protoClass()
            proto.account = 'DU1'
            proto.contract.conId = 101
            proto.contract.symbol = 'A' * 33
            proto.contract.secType = 'STK'
            proto.position = '1'
            decoder.processProtoBuf(61, proto.SerializeToString())
            broker.connectedEvent.emit()

    assert not broker.wrapper.positions


def test_order_callback_limit_fails_before_adding_overflow_trade(monkeypatch):
    broker = IB()
    monkeypatch.setitem(startup_sync_guard._STARTUP_CALLBACK_LIMITS, 'openOrder', 1)
    first_order = Order(orderId=1, clientId=11, permId=101)
    overflow_order = Order(orderId=2, clientId=11, permId=102)

    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            broker.wrapper.openOrder(1, Contract(conId=101), first_order, OrderState(status='Submitted'))
            broker.wrapper.openOrder(2, Contract(conId=102), overflow_order, OrderState(status='Submitted'))
            broker.connectedEvent.emit()

    assert len(broker.wrapper.trades) == 1
    assert 101 in broker.wrapper.permId2Trade
    assert 102 not in broker.wrapper.permId2Trade


def test_completed_order_callback_limit_fails_before_appending_overflow(monkeypatch):
    broker = IB()
    monkeypatch.setitem(startup_sync_guard._STARTUP_CALLBACK_LIMITS, 'completedOrder', 1)
    request = broker.wrapper.requests.open(SingletonKey('completedOrders'), container=[])

    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            broker.wrapper.completedOrder(Contract(conId=101), Order(orderId=1, permId=101), OrderState())
            broker.wrapper.completedOrder(Contract(conId=102), Order(orderId=2, permId=102), OrderState())
            broker.connectedEvent.emit()

    assert len(request.container) == 1
    assert 101 in broker.wrapper.permId2Trade
    assert 102 not in broker.wrapper.permId2Trade


def test_oversized_record_fails_before_callback_mutates_cache(monkeypatch):
    broker = IB()
    monkeypatch.setattr(startup_sync_guard, '_MAX_STARTUP_RECORD_CHARS', 32)

    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            broker.wrapper.position('DU1', Contract(conId=101, symbol='A' * 33), 1, 10)
            broker.connectedEvent.emit()

    assert not broker.wrapper.positions


def test_startup_callback_budget_limits_total_rows(monkeypatch):
    broker = IB()
    monkeypatch.setattr(startup_sync_guard, '_MAX_STARTUP_CALLBACKS', 1)

    with pytest.raises(ConnectionError, match='synchronization failed'):
        with guard_startup_sync(broker):
            broker.wrapper.position('DU1', Contract(conId=101), 1, 10)
            broker.wrapper.updateAccountValue('NetLiquidation', '1000', 'USD', 'DU1')
            broker.connectedEvent.emit()

    assert len(broker.wrapper.positions['DU1']) == 1
    assert not broker.wrapper.accountValues


def test_bounded_conditional_decimal_order_is_preserved():
    broker = IB()
    events = []
    broker.connectedEvent.connect(lambda: events.append(True), keep_ref=True)
    order = Order(orderId=1, clientId=11, permId=101, lmtPrice=Decimal('12.345'))
    order.conditions.append(PriceCondition(price=12.0, conId=101))

    with guard_startup_sync(broker):
        broker.wrapper.openOrder(1, Contract(conId=101), order, OrderState(status='Submitted'))
        broker.connectedEvent.emit()

    assert events == [True]
    assert broker.wrapper.permId2Trade[101].order.lmtPrice == Decimal('12.345')
