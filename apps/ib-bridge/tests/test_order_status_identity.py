from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.trading import TradingService


def trade(account='DU1', client=1, perm=100, security='STK'):
    contract = SimpleNamespace(secType=security, conId=123, symbol='ABC')
    order = SimpleNamespace(orderId=10, account=account, clientId=client, permId=perm,
                            action='BUY', orderType='LMT', totalQuantity=10, lmtPrice=1, auxPrice=0, tif='DAY')
    return SimpleNamespace(contract=contract, order=order, orderStatus=SimpleNamespace(status='Submitted'))


def fill(account='DU1', client=1, perm=100, security='STK'):
    execution = SimpleNamespace(orderId=10, acctNumber=account, clientId=client, permId=perm,
                                side='BOT', shares=2, price=1, time=datetime.now(UTC))
    return SimpleNamespace(contract=SimpleNamespace(secType=security, conId=123, symbol='ABC'), execution=execution)


def client(accounts, trades, fills):
    async def managed(): return accounts
    async def open_trades(): return trades
    async def cached(): return fills
    return SimpleNamespace(managed_accounts=managed, open_trades=open_trades, fills=cached,
                           _session_generation=1, is_connected=lambda: True)


@pytest.mark.asyncio
async def test_order_id_collision_requires_explicit_client_and_account():
    service = TradingService(Settings(env='test'))
    service._client = client(['DU1', 'DU2'], [trade('DU1', 1, 100), trade('DU1', 2, 200), trade('DU2', 1, 300)], [])
    with pytest.raises(TradingValidationError, match='Select an account'):
        await service.get_order_status('10')
    with pytest.raises(TradingValidationError, match='ambiguous'):
        await service.get_order_status('10', requested_account='DU1')
    result = await service.get_order_status('10', requested_account='DU1', client_id=2)
    assert result.account == 'DU1' and result.client_id == 2 and result.perm_id == 200
    assert result.status == 'Submitted' and result.contract_id == 123
    other = await service.get_order_status('10', requested_account='DU2', client_id=1)
    assert other.perm_id == 300 and other.account == 'DU2'


@pytest.mark.asyncio
async def test_unproven_or_conflicting_order_fill_identity_fails_closed():
    service = TradingService(Settings(env='test'))
    service._client = client(['DU1'], [trade(perm=100)], [fill(perm=200)])
    with pytest.raises(TradingValidationError, match='ambiguous'):
        await service.get_order_status('10')
    service._client = client(['DU1'], [trade(perm=0)], [fill(perm=100)])
    with pytest.raises(TradingValidationError, match='permanent IDs'):
        await service.get_order_status('10')
    service._client = client(['DU1'], [trade(account='')], [])
    with pytest.raises(TradingValidationError, match='account identity'):
        await service.get_order_status('10')
    service._client = client(['DU1'], [trade(client=None)], [])
    with pytest.raises(TradingValidationError, match='client ID'):
        await service.get_order_status('10')
    invalid = trade()
    invalid.contract.conId = 0
    service._client = client(['DU1'], [invalid], [])
    with pytest.raises(TradingValidationError, match='contract identity'):
        await service.get_order_status('10')
    service._client = client(['DU1'], [trade()], [fill()])
    assert (await service.get_order_status('10')).status == 'Submitted'


@pytest.mark.asyncio
async def test_fill_only_and_nonstock_are_not_misclassified():
    service = TradingService(Settings(env='test'))
    service._client = client(['DU1'], [], [fill(security='OPT')])
    result = await service.get_order_status('10')
    assert result.status == 'UNKNOWN' and result.quantity is None
    assert result.instrument_type is None and result.sec_type == 'OPT' and result.client_id == 1
    service._client = client(['DU1'], [], [])
    missing = await service.get_order_status('10', client_id=1)
    assert missing.status == 'UNKNOWN' and missing.instrument_type is None and missing.account == 'DU1'
    assert 'incomplete' in missing.message


@pytest.mark.asyncio
async def test_isolated_snapshot_does_not_imply_cached_order_status():
    from app.services.bounded_execution_collector import BoundedExecutions

    observed = fill()
    observed.execution.execId = 'test.01'
    service = TradingService(Settings(env='test'))
    service._client = client(['DU1'], [], [])
    service._client.ib = object()
    service._client.connected_mode = 'paper'
    async def snapshot(*, account):
        return BoundedExecutions((observed,), 1, False), True
    service._client.request_execution_snapshot = snapshot
    assert len((await service.get_broker_execution_snapshot()).executions) == 1
    status = await service.get_order_status('10')
    assert status.status == 'UNKNOWN' and status.source == 'broker_lookup_miss'
    assert 'incomplete' in status.message


@pytest.mark.asyncio
async def test_changed_session_and_shared_combo_ids_are_rejected():
    service = TradingService(Settings(env='test'))
    service._client = client(['DU1'], [trade(security='BAG')], [fill(security='BAG')])
    with pytest.raises(TradingValidationError, match='Combination'):
        await service.get_order_status('10')
    service._client = client(['DU1'], [], [])
    async def reconnect():
        service._client._session_generation += 1
        return []
    service._client.fills = reconnect
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_order_status('10')
