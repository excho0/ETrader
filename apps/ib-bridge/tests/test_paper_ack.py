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
