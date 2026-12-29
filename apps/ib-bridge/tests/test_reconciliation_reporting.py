import asyncio
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.db import OrderLifecycleRecord, database, initialize_database
from app.services.trading import TradingService


@pytest.fixture
def service(tmp_path):
    initialize_database(str(tmp_path / 'reconcile.sqlite'))
    result = TradingService(Settings(env='test'))
    yield result
    if not database.is_closed():
        database.close()


def set_broker(service, ids, positions=(), connected=True):
    async def trades():
        return [SimpleNamespace(order=SimpleNamespace(orderId=order_id)) for order_id in ids]
    async def position_snapshot():
        return list(positions)
    service._client.open_trades = trades
    service._client.positions = position_snapshot
    service._client.is_connected = lambda: connected
    service._client._session_generation = 1


def test_observation_keeps_discrepancies_and_does_not_rewrite_history(service):
    service._record_order_lifecycle(order_id='10', source_event_type='submission', payload={},
                                    latest_status='Submitted', symbol='AAPL')
    set_broker(service, [20])
    before = list(OrderLifecycleRecord.select().dicts())
    first = asyncio.run(service.reconcile_broker_state())
    second = asyncio.run(service.reconcile_broker_state())
    assert first.unknown_broker_order_ids == second.unknown_broker_order_ids == ['20']
    assert first.stale_local_active_order_ids == second.stale_local_active_order_ids == ['10']
    assert list(OrderLifecycleRecord.select().dicts()) == before
    assert not first.healthy and not first.reconciliation_complete


def test_matching_or_disconnected_snapshot_never_claims_complete(service):
    set_broker(service, [], connected=False)
    result = asyncio.run(service.reconcile_broker_state())
    assert not result.connected and not result.healthy and not result.reconciliation_complete
    assert 'incomplete' in result.summary[-1]
    set_broker(service, [], connected=True)
    result = asyncio.run(service.reconcile_broker_state())
    assert result.connected and not result.healthy and not result.reconciliation_complete
    assert not result.unknown_broker_order_ids and not result.stale_local_active_order_ids


def test_reconciliation_rejects_session_change_between_snapshots(service):
    set_broker(service, [])

    async def changed_positions():
        service._client._session_generation += 1
        return []

    service._client.positions = changed_positions
    with pytest.raises(TradingValidationError, match='session changed'):
        asyncio.run(service.reconcile_broker_state())


def test_connected_reconciliation_requires_session_identity(service):
    set_broker(service, [])
    service._client._session_generation = None
    with pytest.raises(TradingValidationError, match='session identity'):
        asyncio.run(service.reconcile_broker_state())


def test_colliding_broker_order_ids_are_counted_separately_and_flagged(service):
    set_broker(service, [10, 10])
    result = asyncio.run(service.reconcile_broker_state())
    assert result.broker_open_order_count == 2
    assert any('collide' in message for message in result.summary)
    assert not result.healthy and not result.reconciliation_complete


def test_equal_unscoped_order_ids_do_not_establish_a_match(service):
    service._record_order_lifecycle(order_id='10', source_event_type='submission', payload={},
                                    latest_status='Submitted', symbol='AAPL')
    set_broker(service, [10])
    result = asyncio.run(service.reconcile_broker_state())
    assert result.unknown_broker_order_ids == ['10']
    assert result.stale_local_active_order_ids == ['10']
    assert not result.healthy and not result.reconciliation_complete


def test_scoped_identity_requires_all_fields_to_match(service):
    identity = dict(broker_account='DU1', broker_client_id=3, broker_perm_id=42, broker_contract_id=123)
    service._record_order_lifecycle(order_id='10', source_event_type='submission', payload=identity,
                                    latest_status='Submitted', symbol='AAPL')
    set_broker(service, [])

    async def trades():
        return [SimpleNamespace(order=SimpleNamespace(orderId=10, account='DU1', clientId=3, permId=42),
                                contract=SimpleNamespace(conId=123))]

    service._client.open_trades = trades
    result = asyncio.run(service.reconcile_broker_state())
    assert result.unknown_broker_order_ids == result.stale_local_active_order_ids == []
    identity['broker_account'] = 'DU2'
    service._record_order_lifecycle(order_id='10', source_event_type='submission', payload=identity,
                                    latest_status='Submitted', symbol='AAPL')
    result = asyncio.run(service.reconcile_broker_state())
    assert result.unknown_broker_order_ids == []
    assert result.stale_local_active_order_ids == ['10']


def test_lifecycle_keeps_colliding_scoped_orders_separate(service):
    for account, perm, status in [('DU1', 42, 'Submitted'), ('DU2', 43, 'Filled')]:
        service._record_order_lifecycle(
            order_id='10', source_event_type='submission', latest_status=status, symbol='AAPL',
            payload=dict(broker_account=account, broker_client_id=3, broker_perm_id=perm, broker_contract_id=123),
        )
    set_broker(service, [])

    async def trades():
        return [SimpleNamespace(order=SimpleNamespace(orderId=10, account='DU1', clientId=3, permId=42),
                                contract=SimpleNamespace(conId=123))]

    service._client.open_trades = trades
    result = asyncio.run(service.reconcile_broker_state())
    assert result.unknown_broker_order_ids == result.stale_local_active_order_ids == []
    assert len(service._reconciliation_lifecycle_rows()) == 2


async def test_legacy_missing_and_fill_do_not_hide_active_lifecycle(service):
    service._record_order_lifecycle(order_id='10', source_event_type='order_submitted', payload={},
                                    latest_status='Submitted', symbol='AAPL')
    service._record_order_lifecycle(order_id='10', source_event_type='broker_reconcile_missing', payload={},
                                    latest_status='BrokerMissing', symbol='AAPL')
    service._record_order_lifecycle(order_id='10', source_event_type='broker_fill', payload={},
                                    latest_status='Filled', symbol='AAPL')
    rows = service._reconciliation_lifecycle_rows()
    assert len(rows) == 1 and rows[0].latest_status == 'Submitted'
    set_broker(service, [])
    result = await service.reconcile_broker_state()
    assert result.legacy_broker_missing_event_count == 1
    assert result.unmatched_local_active_row_count == 1
    assert not result.reconciliation_complete
    history = await service.get_order_history()
    missing = next(row for row in history if row.source_event_type == 'broker_reconcile_missing')
    assert missing.latest_status == 'UNKNOWN' and 'does not establish' in missing.notice
    assert OrderLifecycleRecord.select().where(OrderLifecycleRecord.latest_status == 'BrokerMissing').count() == 1


def test_position_symbol_alone_cannot_attribute_another_account_or_contract(service):
    service._record_order_lifecycle(order_id='10', source_event_type='order_submitted',
        payload=dict(broker_account='DU1', broker_contract_id=123, broker_sec_type='STK'),
        latest_status='Filled', symbol='AAPL')
    positions = [
        SimpleNamespace(account='DU2', position=1, contract=SimpleNamespace(conId=123, secType='STK', symbol='AAPL')),
        SimpleNamespace(account='DU1', position=1, contract=SimpleNamespace(conId=456, secType='STK', symbol='AAPL')),
    ]
    set_broker(service, [], positions=positions)
    result = asyncio.run(service.reconcile_broker_state())
    assert result.unexpected_position_symbols == ['AAPL']
    assert not result.healthy


def test_scoped_position_identity_matches_without_symbol_fallback(service):
    service._record_order_lifecycle(order_id='10', source_event_type='order_submitted',
        payload=dict(broker_account='DU1', broker_contract_id=123, broker_sec_type='STK'),
        latest_status='Filled', symbol='AAPL')
    positions = [SimpleNamespace(account='DU1', position=1, contract=SimpleNamespace(conId=123, secType='STK', symbol='AAPL'))]
    set_broker(service, [], positions=positions)
    result = asyncio.run(service.reconcile_broker_state())
    assert result.unexpected_position_symbols == []
    assert not result.reconciliation_complete


def test_unscoped_terminal_event_cannot_hide_another_active_order(service):
    service._record_order_lifecycle(order_id="10", source_event_type="submission",
                                    payload={}, latest_status="Submitted")
    service._record_order_lifecycle(order_id="10", source_event_type="submission",
                                    payload={}, latest_status="Cancelled")
    set_broker(service, [])
    rows = service._reconciliation_lifecycle_rows()
    assert len(rows) == 2
    result = asyncio.run(service.reconcile_broker_state())
    assert result.stale_local_active_order_ids == ["10"]
    assert not result.reconciliation_complete


def test_unscoped_event_does_not_supersede_scoped_identity(service):
    service._record_order_lifecycle(order_id="10", source_event_type="submission",
        payload=dict(broker_account="DU1", broker_client_id=3, broker_perm_id=42, broker_contract_id=123),
        latest_status="Submitted")
    service._record_order_lifecycle(order_id="10", source_event_type="submission",
                                    payload={}, latest_status="Filled")
    assert len(service._reconciliation_lifecycle_rows()) == 2


def test_unmatched_row_counts_preserve_colliding_order_ids(service):
    for account in ("DU1", "DU2"):
        service._record_order_lifecycle(order_id="10", source_event_type="submission",
            payload=dict(broker_account=account, broker_client_id=3, broker_perm_id=42, broker_contract_id=123),
            latest_status="Submitted")
    set_broker(service, [10, 10])
    result = asyncio.run(service.reconcile_broker_state())
    assert result.unknown_broker_order_ids == ["10"]
    assert result.stale_local_active_order_ids == ["10"]
    assert result.unmatched_broker_order_row_count == 2
    assert result.unmatched_local_active_row_count == 2
    assert not result.reconciliation_complete


def test_duplicate_scoped_identity_is_ambiguous_on_both_sides(service):
    identity = dict(broker_account="DU1", broker_client_id=3, broker_perm_id=42, broker_contract_id=123)
    service._record_order_lifecycle(order_id="10", source_event_type="submission",
                                    payload=identity, latest_status="Submitted")
    async def trades():
        order = SimpleNamespace(orderId=10, account="DU1", clientId=3, permId=42)
        trade = SimpleNamespace(order=order, contract=SimpleNamespace(conId=123, secType="STK"))
        return [trade, trade]
    set_broker(service, [])
    service._client.open_trades = trades
    result = asyncio.run(service.reconcile_broker_state())
    assert result.local_identity_ambiguous_count == 1
    assert result.broker_identity_ambiguous_count == 2
    assert result.local_identity_not_observed_count == result.broker_identity_not_recorded_count == 0


def test_discrepancy_counts_distinguish_missing_identity_from_absence(service):
    service._record_order_lifecycle(order_id="10", source_event_type="submission",
                                    payload={}, latest_status="Submitted")
    service._record_order_lifecycle(order_id="11", source_event_type="submission",
        payload=dict(broker_account="DU1", broker_client_id=3, broker_perm_id=42, broker_contract_id=123),
        latest_status="Submitted")
    set_broker(service, [20])
    result = asyncio.run(service.reconcile_broker_state())
    assert result.local_identity_missing_count == 1
    assert result.local_missing_identity_fields == {"account": 1, "client": 1, "contract": 1, "permanent": 1}
    assert result.local_identity_not_observed_count == 1
    assert result.broker_identity_missing_count == 1
    assert result.local_identity_ambiguous_count == result.broker_identity_ambiguous_count == 0
    assert result.unmatched_local_active_row_count == 2
    assert result.unmatched_broker_order_row_count == 1
    assert not result.reconciliation_complete


def test_reconciliation_history_overflow_fails_without_using_partial_results(service, monkeypatch):
    from app.services import trading

    class OversizedQuery:
        def order_by(self, *args):
            return self

        def iterator(self):
            # Even ignored legacy rows count toward the resource budget.
            for _ in range(100_001):
                yield SimpleNamespace(source_event_type="broker_fill", latest_status="Filled")

    monkeypatch.setattr(trading.OrderLifecycleRecord, "select", lambda: OversizedQuery())
    set_broker(service, [])
    with pytest.raises(TradingValidationError, match="history exceeds"):
        asyncio.run(service.reconcile_broker_state())


def test_pending_cancel_remains_active_and_scoped(service):
    trade = SimpleNamespace(order=SimpleNamespace(account="DU1", clientId=3, permId=42),
                            contract=SimpleNamespace(conId=123, secType="STK"))
    identity = service._cancellation_identity(trade)
    service._record_order_lifecycle(order_id="10", source_event_type="order_cancel_requested",
                                    payload=identity, latest_status="PendingCancel")
    set_broker(service, [])
    result = asyncio.run(service.reconcile_broker_state())
    assert result.stale_local_active_order_ids == ["10"]
    assert identity["broker_account"] == "DU1" and identity["broker_contract_id"] == 123
    assert not result.reconciliation_complete
