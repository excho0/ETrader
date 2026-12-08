from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def trade(order_id, account):
    return SimpleNamespace(order=SimpleNamespace(orderId=order_id, account=account, clientId=11))


def client_for(trades, *, binding=(1, 'DU123')):
    client = IBGatewayClient(Settings(env='test'))
    sent = []
    async def require(expected):
        if expected != binding:
            raise TradingValidationError('Session changed')
    client._require_paper_order_binding = require
    client._paper_order_binding = lambda: binding
    def cancel(order):
        sent.append(order.orderId)
        return next(t for t in trades if t.order is order)
    client._ib = SimpleNamespace(openTrades=lambda: trades, cancelOrder=cancel, client=SimpleNamespace(clientId=11))
    return client, sent


async def test_bulk_checks_every_account_before_any_request():
    for account in ('DU999', ''):
        client, sent = client_for([trade(1, 'DU123'), trade(2, account)])
        with pytest.raises(TradingValidationError, match='account identity'):
            await client.cancel_paper_orders(binding=(1, 'DU123'))
        assert sent == []


async def test_single_cancel_is_scoped_and_requires_unique_visible_id():
    client, sent = client_for([trade(1, 'DU123'), trade(2, 'DU999')])
    result = await client.cancel_paper_orders(binding=(1, 'DU123'), order_id=1)
    assert result[0].order.orderId == 1 and sent == [1]
    client, sent = client_for([trade(1, 'DU123'), trade(1, 'DU123')])
    with pytest.raises(ValueError, match='exactly one'):
        await client.cancel_paper_orders(binding=(1, 'DU123'), order_id=1)
    assert sent == []


async def test_reconnect_and_partial_failure_are_not_reported_as_success():
    client, sent = client_for([trade(1, 'DU123'), trade(2, 'DU123')])
    client._paper_order_binding = lambda: (2, 'DU123')
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.cancel_paper_orders(binding=(1, 'DU123'))
    assert sent == []
    client, sent = client_for([trade(1, 'DU123'), trade(2, 'DU123')])
    def cancel(order):
        sent.append(order.orderId)
        if order.orderId == 2:
            raise RuntimeError('connection lost')
        return trade(order.orderId, order.account)
    client._ib.cancelOrder = cancel
    with pytest.raises(TradingValidationError, match='earlier requests may have been sent'):
        await client.cancel_paper_orders(binding=(1, 'DU123'))
    assert sent == [1, 2]


async def test_live_and_unconfigured_sessions_are_denied_before_cancellation():
    client = IBGatewayClient(Settings(env='test', ib_target_mode='live'))
    async def ensure(): pass
    client.ensure_connected = ensure
    client._ib = SimpleNamespace(isConnected=lambda: True)
    with pytest.raises(TradingValidationError, match='Paper order requires'):
        await client.cancel_paper_orders(binding=(1, 'DU123'))


async def test_service_uses_execution_lock_and_returns_pending_notice():
    service = TradingService(Settings(env='test'))
    active = []
    async def capture():
        assert service._runtime.execution_lock.locked()
        return (1, 'DU123')
    async def cancel(*, binding, order_id):
        assert service._runtime.execution_lock.locked() and binding == (1, 'DU123')
        active.append(order_id)
        return [SimpleNamespace(order=SimpleNamespace(orderId=order_id, action='SELL', orderType='STP', totalQuantity=1),
            contract=SimpleNamespace(symbol='ABC'), orderStatus=SimpleNamespace(status='PendingCancel'))]
    async def audit(*args): pass
    service._capture_paper_order_binding = capture
    service._client.cancel_paper_orders = cancel
    service._write_audit_event = audit
    service._record_order_lifecycle = lambda **kwargs: None
    result = await service.cancel_order('4')
    assert active == [4] and result.status == 'PendingCancel' and 'confirm' in result.notice


async def test_bulk_cancel_response_reports_requests_not_confirmed_cancellations():
    service = TradingService(Settings(env='test'))
    async def capture(): return (1, 'DU123')
    async def cancel(*, binding):
        return [SimpleNamespace(order=SimpleNamespace(orderId=4, action='SELL', orderType='LMT',
                                totalQuantity=1, lmtPrice=10, tif='DAY'),
                                contract=SimpleNamespace(symbol='ABC'))]
    audits = []
    async def audit(*args): audits.append(args)
    service._capture_paper_order_binding = capture
    service._client.cancel_paper_orders = cancel
    service._write_audit_event = audit
    service._record_order_lifecycle = lambda **kwargs: None
    response = await service.cancel_all_open_orders()
    assert response.requested_order_ids == ['4'] and response.count == 1
    assert 'canceled_order_ids' not in response.model_dump()
    assert audits[0][1]['requested_order_ids'] == ['4']


async def test_cancellation_does_not_target_other_or_unknown_api_clients():
    own, external = trade(1, 'DU123'), trade(2, 'DU123')
    external.order.clientId = 12
    client, sent = client_for([own, external])
    with pytest.raises(TradingValidationError, match='another or unknown API client'):
        await client.cancel_paper_orders(binding=(1, 'DU123'))
    assert sent == []
    with pytest.raises(TradingValidationError, match='another or unknown API client'):
        await client.cancel_paper_orders(binding=(1, 'DU123'), order_id=2)
    assert sent == []


@pytest.fixture(autouse=True)
def isolated_guard_boundary(monkeypatch):
    # These tests exercise broker binding independently; guard enforcement is
    # covered by dedicated process and service integration tests.
    from app.services import execution_guard
    from contextlib import nullcontext
    monkeypatch.setattr(execution_guard, "hold", lambda _: nullcontext())
    monkeypatch.setattr(execution_guard, "assert_owned", lambda: None)
    monkeypatch.setattr(execution_guard, "mark_effect_possible", lambda: None)
