import asyncio
from types import SimpleNamespace

import pytest
from eventkit import Event

from app.core.errors import TradingValidationError
from app.services.paper_ack import PaperAcknowledgements


def make_trade(order_id=1, reference='ETabc-0', account='DU123', con_id=42, status='PendingSubmit'):
    return SimpleNamespace(order=SimpleNamespace(orderId=order_id, account=account, orderRef=reference),
                           contract=SimpleNamespace(conId=con_id), orderStatus=SimpleNamespace(status=status))


def client():
    return SimpleNamespace(ib=SimpleNamespace(orderStatusEvent=Event()), _paper_order_binding=lambda: (1, 'DU123'))


async def test_local_pending_submit_is_not_broker_acknowledgement():
    broker = client()
    order = make_trade()
    with PaperAcknowledgements(broker, (1, 'DU123')) as ack:
        with pytest.raises(TradingValidationError, match='acknowledgement incomplete'):
            await ack.wait([order], 42, 'ETabc', 0.02)


async def test_all_bracket_legs_require_matching_broker_callbacks():
    broker = client()
    legs = [make_trade(i + 1, f'ETabc-{i}') for i in range(3)]
    with PaperAcknowledgements(broker, (1, 'DU123')) as ack:
        for leg in legs[:2]:
            leg.orderStatus.status = 'Submitted'
            broker.ib.orderStatusEvent.emit(leg)
        with pytest.raises(TradingValidationError, match='acknowledgement incomplete'):
            await ack.wait(legs, 42, 'ETabc', 0.02)
        legs[2].orderStatus.status = 'PreSubmitted'
        broker.ib.orderStatusEvent.emit(legs[2])
        await ack.wait(legs, 42, 'ETabc', 0.02)
    assert len(broker.ib.orderStatusEvent) == 0


async def test_both_oca_legs_require_matching_broker_callbacks():
    broker = client()
    legs = [make_trade(11, 'EToca-0'), make_trade(12, 'EToca-1')]
    with PaperAcknowledgements(broker, (1, 'DU123')) as ack:
        legs[0].orderStatus.status = 'Submitted'
        broker.ib.orderStatusEvent.emit(legs[0])
        with pytest.raises(TradingValidationError, match='acknowledgement incomplete'):
            await ack.wait(legs, 42, 'EToca', 0.02)

        legs[1].orderStatus.status = 'PreSubmitted'
        broker.ib.orderStatusEvent.emit(legs[1])
        await ack.wait(legs, 42, 'EToca', 0.02)
    assert len(broker.ib.orderStatusEvent) == 0


async def test_wrong_account_reference_and_missing_identity_do_not_acknowledge():
    broker = client()
    order = make_trade()
    other = make_trade(account='DU999', status='Submitted')
    with PaperAcknowledgements(broker, (1, 'DU123')) as ack:
        broker.ib.orderStatusEvent.emit(other)
        with pytest.raises(TradingValidationError, match='acknowledgement incomplete'):
            await ack.wait([order], 42, 'ETabc', 0.02)
        order.order.orderRef = 'wrong'
        with pytest.raises(TradingValidationError, match='identity is uncertain'):
            await ack.wait([order], 42, 'ETabc', 0.02)


async def test_session_change_during_wait_fails_closed():
    broker = client()
    order = make_trade()
    async def change():
        await asyncio.sleep(0.01)
        broker._paper_order_binding = lambda: (2, 'DU123')
    with PaperAcknowledgements(broker, (1, 'DU123')) as ack:
        task = asyncio.create_task(change())
        with pytest.raises(TradingValidationError, match='session changed'):
            await ack.wait([order], 42, 'ETabc', 0.2)
        await task


async def test_real_ib_async_wrapper_status_callback_acknowledges_without_network(monkeypatch):
    from ib_async import Contract, IB, Order

    ib = IB()
    broker = SimpleNamespace(ib=ib, _paper_order_binding=lambda: (1, 'DU123'))
    sent = []
    monkeypatch.setattr(ib.client, 'getReqId', lambda: 77)
    monkeypatch.setattr(ib.client, 'placeOrder', lambda order_id, contract, order: sent.append(order_id))
    ib.wrapper.clientId = 5
    contract = Contract(conId=42, symbol='ABC', secType='STK', exchange='SMART', currency='USD')
    order = Order(action='BUY', orderType='LMT', totalQuantity=1, lmtPrice=10,
                  account='DU123', orderRef='ETabc-0')
    with PaperAcknowledgements(broker, (1, 'DU123')) as ack:
        trade = ib.placeOrder(contract, order)
        assert sent == [77] and trade.orderStatus.status == 'PendingSubmit' and not ack.seen
        ib.wrapper.orderStatus(77, 'Submitted', 0, 1, 0, 123456, 0, 0, 5, '', 0)
        await ack.wait([trade], 42, 'ETabc', 0.05)
        assert trade.orderStatus.status == 'Submitted'


async def test_real_ib_async_wrapper_wrong_client_status_is_not_acknowledgement(monkeypatch):
    from ib_async import Contract, IB, Order

    ib = IB()
    broker = SimpleNamespace(ib=ib, _paper_order_binding=lambda: (1, 'DU123'))
    monkeypatch.setattr(ib.client, 'getReqId', lambda: 77)
    monkeypatch.setattr(ib.client, 'placeOrder', lambda *args: None)
    ib.wrapper.clientId = 5
    order = Order(action='BUY', orderType='LMT', totalQuantity=1, lmtPrice=10,
                  account='DU123', orderRef='ETabc-0')
    with PaperAcknowledgements(broker, (1, 'DU123')) as ack:
        trade = ib.placeOrder(Contract(conId=42), order)
        ib.wrapper.orderStatus(77, 'Submitted', 0, 1, 0, 123456, 0, 0, 6, '', 0)
        with pytest.raises(TradingValidationError, match='acknowledgement incomplete'):
            await ack.wait([trade], 42, 'ETabc', 0.02)
