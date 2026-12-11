import asyncio
from types import SimpleNamespace

import pytest
from ib_async import Contract, IB, Order, OrderStatus, Trade

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def order(order_id, client_id, remaining):
    return Trade(contract=Contract(conId=123, symbol='ABC'),
                 order=Order(orderId=order_id, clientId=client_id, account='DU123', action='BUY', totalQuantity=10),
                 orderStatus=OrderStatus(status='Submitted', remaining=remaining))


def client_with_snapshot(snapshot_fn, local):
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.03))
    client._session_generation = 1
    broker = IB()
    broker.isConnected = lambda: True
    broker.openTrades = lambda: local
    broker.managedAccounts = lambda: ['DU123']
    broker.reqAllOpenOrdersAsync = snapshot_fn
    client._ib = broker
    async def connected(): pass
    client.ensure_connected = connected
    return client


async def test_malformed_open_order_callback_rejects_partial_risk_snapshot(caplog):
    client = client_with_snapshot(None, [])
    decoder = client.ib.client.decoder
    original = decoder._protoDispatch[5]

    async def snapshot():
        proto = decoder._protoDispatch[5].protoClass()
        proto.contract.symbol = 'PRIVATE_MALFORMED_OPEN_ORDER'
        decoder.processProtoBuf(5, proto.SerializeToString())
        return []

    client.ib.reqAllOpenOrdersAsync = snapshot
    with pytest.raises(TradingValidationError, match='snapshot failed'):
        await client.risk_open_trades()
    assert 'PRIVATE_MALFORMED' not in caplog.text
    assert decoder._protoDispatch[5] is original


async def test_snapshot_adds_other_client_order_without_losing_pending_local_order():
    local, external = order(1, 11, 0), order(2, 12, 7)
    async def snapshot(): return [local, external]
    client = client_with_snapshot(snapshot, [local])
    service = TradingService(Settings(env='test'))
    service._client = client
    async def qualify(_): return Contract(conId=123, symbol='ABC')
    async def positions(): return []
    client.qualify_contract = qualify
    client.positions = positions
    result = await service.get_symbol_exposure(symbol='ABC', exchange='SMART', currency='USD', primary_exchange=None)
    assert result.open_order_count == 2 and result.open_buy_quantity == 17


async def test_snapshot_timeout_poison_blocks_repeat_until_new_session():
    async def timeout(): await asyncio.sleep(1)
    client = client_with_snapshot(timeout, [])
    with pytest.raises(TradingValidationError, match='snapshot failed'):
        await client.risk_open_trades()
    with pytest.raises(TradingValidationError, match='until reconnect'):
        await client.risk_open_trades()
    client._session_generation = 2
    async def snapshot(): return []
    client._ib.reqAllOpenOrdersAsync = snapshot
    assert await client.risk_open_trades() == []


async def test_cancelled_snapshot_poisons_session():
    entered = asyncio.Event()
    async def pending():
        entered.set()
        await asyncio.Event().wait()
    client = client_with_snapshot(pending, [])
    task = asyncio.create_task(client.risk_open_trades())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(TradingValidationError, match='until reconnect'):
        await client.risk_open_trades()


async def test_session_change_and_missing_response_fail_closed():
    client = client_with_snapshot(None, [])
    async def changed():
        client._session_generation += 1
        return []
    client._ib.reqAllOpenOrdersAsync = changed
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.risk_open_trades()
    async def missing(): return None
    client._ib.reqAllOpenOrdersAsync = missing
    with pytest.raises(TradingValidationError, match='snapshot failed'):
        await client.risk_open_trades()


async def test_replaced_broker_object_is_never_combined_with_original_snapshot():
    local = order(1, 11, 1)
    client = client_with_snapshot(None, [local])
    original = client._ib
    replacement = SimpleNamespace(isConnected=lambda: True, openTrades=lambda: [order(2, 12, 2)],
                                  managedAccounts=lambda: ['DU123'])
    async def snapshot():
        client._ib = replacement
        return [local]
    original.reqAllOpenOrdersAsync = snapshot
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.risk_open_trades()
    assert client._observation_poisoned_generation == 1
    with pytest.raises(TradingValidationError, match='until reconnect'):
        await client.risk_open_trades()


@pytest.mark.parametrize('error_type', [RuntimeError, TradingValidationError])
async def test_snapshot_failure_does_not_expose_broker_error(error_type):
    async def fail(): raise error_type('PRIVATE_BROKER_CANARY')
    client = client_with_snapshot(fail, [])
    with pytest.raises(TradingValidationError) as error:
        await client.risk_open_trades()
    assert 'PRIVATE_BROKER_CANARY' not in str(error.value)
    assert error.value.__suppress_context__


async def test_symbol_exposure_rejects_replacement_during_final_account_check():
    client = client_with_snapshot(lambda: None, [])
    service = TradingService(Settings(env='test'))
    service._client = client
    async def qualify(_): return Contract(conId=123, symbol='ABC')
    async def positions(): return []
    async def trades(): return []
    calls = 0
    async def accounts():
        nonlocal calls
        calls += 1
        if calls == 2:
            client._ib = SimpleNamespace(isConnected=lambda: True)
        return ['DU123']
    client.qualify_contract, client.positions, client.risk_open_trades, client.managed_accounts = qualify, positions, trades, accounts
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_symbol_exposure(symbol='ABC', exchange='SMART', currency='USD', primary_exchange=None)
