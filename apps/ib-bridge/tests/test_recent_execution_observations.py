from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.db import OrderLifecycleRecord, database, initialize_database
from app.services.trading import TradingService


@pytest.fixture
def service(tmp_path):
    initialize_database(str(tmp_path / 'executions.sqlite'))
    result = TradingService(Settings(env='test'))
    yield result
    if not database.is_closed():
        database.close()


def fill(account='DU1', sec_type='STK', execution_id='exec-1', price=12):
    return SimpleNamespace(contract=SimpleNamespace(secType=sec_type, conId=123, symbol='ABC'),
        execution=SimpleNamespace(acctNumber=account, execId=execution_id, clientId=7, orderRef='reference',
            shares=2, price=price, side='BOT', time=datetime(2026,12,7,tzinfo=UTC), orderId=10, permId=20))


def client(accounts, fills):
    async def managed(): return accounts
    async def cached(): return fills
    return SimpleNamespace(managed_accounts=managed, fills=cached, _session_generation=1, is_connected=lambda: True)


@pytest.mark.asyncio
async def test_reading_partial_fill_never_changes_order_lifecycle(service):
    service._record_order_lifecycle(order_id='10', source_event_type='submission', payload={}, latest_status='Submitted')
    service._client = client(['DU1'], [fill()])
    before = list(OrderLifecycleRecord.select().dicts())
    first = await service.get_recent_executions()
    second = await service.get_recent_executions()
    assert len(first) == len(second) == 1
    assert first[0].execution_id == 'exec-1' and first[0].account == 'DU1'
    assert first[0].contract_id == 123 and first[0].sec_type == 'STK'
    assert (first[0].client_id, first[0].order_id, first[0].perm_id, first[0].order_reference) == (
        7, '10', '20', 'reference',
    )
    assert (second[0].client_id, second[0].order_id, second[0].perm_id) == (7, '10', '20')
    assert 'may be partial' in first[0].notice
    assert list(OrderLifecycleRecord.select().dicts()) == before
    assert service._latest_order_lifecycle_rows()[0].latest_status == 'Submitted'


@pytest.mark.asyncio
async def test_account_filter_precedes_limit_and_preserves_other_security_types(service):
    service._client = client(['DU1', 'DU2'], [fill('DU1', 'OPT')] + [fill('DU2', execution_id=f'e{i}') for i in range(30)])
    with pytest.raises(TradingValidationError, match='Select an account'):
        await service.get_recent_executions()
    result = await service.get_recent_executions('DU1')
    assert len(result) == 1 and result[0].sec_type == 'OPT' and result[0].instrument_type is None
    with pytest.raises(TradingValidationError, match='not available'):
        await service.get_recent_executions('DU3')


@pytest.mark.asyncio
async def test_unknown_account_bad_price_and_reconnect_fail_closed(service):
    service._client = client(['DU1'], [fill(account='')])
    with pytest.raises(TradingValidationError, match='lacks account'):
        await service.get_recent_executions()
    service._client = client(['DU1'], [fill(price=float('nan'))])
    with pytest.raises(TradingValidationError, match='invalid quantity or price'):
        await service.get_recent_executions()
    service._client = client(['DU1'], [fill()])
    async def reconnect():
        service._client._session_generation += 1
        return [fill()]
    service._client.fills = reconnect
    with pytest.raises(TradingValidationError, match='session changed'):
        await service.get_recent_executions()


@pytest.mark.asyncio
async def test_single_cached_fill_does_not_prove_final_order_status(service):
    service._client = client(['DU1'], [fill()])
    async def open_trades(): return []
    service._client.open_trades = open_trades
    result = await service.get_order_status('10')
    assert result.status == 'UNKNOWN' and result.quantity is None and result.source == 'broker_fill'
    assert 'does not establish final order status' in result.message


@pytest.mark.asyncio
async def test_legacy_broker_fill_history_is_not_projected_as_final_order_status(service):
    service._record_order_lifecycle(
        order_id='10', source_event_type='broker_fill', symbol='ABC', quantity=2,
        latest_status='Filled', payload={'status': 'Filled', 'quantity': 2},
    )
    before = list(OrderLifecycleRecord.select().dicts())

    result = (await service.get_order_history())[0]

    assert result.source_event_type == 'broker_fill'
    assert result.instrument_type is None
    assert result.latest_status == 'UNKNOWN' and result.quantity is None
    assert result.payload == {'status': 'Filled', 'quantity': 2}
    assert 'observation only' in result.notice
    assert list(OrderLifecycleRecord.select().dicts()) == before


@pytest.mark.asyncio
async def test_order_history_retains_submitted_status_and_quantity(service):
    service._record_order_lifecycle(
        order_id='11', source_event_type='submission', symbol='ABC', quantity=3,
        latest_status='Submitted', payload={'status': 'Submitted', 'quantity': 3},
    )

    result = (await service.get_order_history())[0]

    assert result.latest_status == 'Submitted' and result.quantity == 3
    assert result.notice is None
