import asyncio
import struct
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ib_async import ComboLeg, Contract, DeltaNeutralContract, Execution, IB, Order, OrderState
from eventkit import Event
from ib_async.util import globalErrorEvent

from app.core.errors import TradingConnectionError
from app.services.bounded_execution_collector import (
    BoundedExecutionCollector,
    BoundedCompletedOrderCollector,
    _execution_history_start_utc,
    _install_wire_limit,
    observe_isolated_executions,
)


def execution(execution_id='one'):
    return Execution(execId=execution_id, acctNumber='DU1', time=datetime.now(UTC))


async def test_collects_matching_callbacks_without_shared_mutation():
    collector = BoundedExecutionCollector(42, limit=2)
    contract = Contract(conId=123, symbol='ABC')
    fill = execution()
    collector.on_execution(99, contract, fill)
    collector.on_end(99)
    assert not collector.future.done()
    collector.on_execution(42, contract, fill)
    contract.symbol, fill.execId = 'CHANGED', 'changed'
    collector.on_end(42)
    result = await collector.future
    assert result.observed_at_least == 1 and not result.truncated
    assert result.fills[0].contract.symbol == 'ABC' and result.fills[0].execution.execId == 'one'


async def test_preserves_bounded_combo_and_delta_neutral_contract_metadata():
    collector = BoundedExecutionCollector(42)
    contract = Contract(secType='BAG', symbol='SPX', strike=5000, right='C')
    contract.comboLegs = [ComboLeg(conId=i + 1, ratio=1, action='BUY', exchange='SMART') for i in range(17)]
    contract.deltaNeutralContract = DeltaNeutralContract(conId=123, delta=0.25, price=1.5)
    collector.on_execution(42, contract, execution())
    contract.comboLegs[0].action = 'SELL'
    contract.deltaNeutralContract.price = 99
    collector.on_end(42)

    result = await collector.future
    saved = result.fills[0].contract
    assert len(saved.comboLegs) == 17 and saved.comboLegs[0].action == 'BUY'
    assert saved.deltaNeutralContract.conId == 123 and saved.deltaNeutralContract.price == 1.5
    assert saved.strike == 5000 and saved.right == 'C'


async def test_overflow_reports_lower_bound_and_ignores_late_callbacks():
    collector = BoundedExecutionCollector(42, limit=2)
    for i in range(100):
        collector.on_execution(42, Contract(), execution(str(i)))
    result = await collector.future
    assert result.truncated and result.observed_at_least == 3 and len(result.fills) == 2
    collector.on_end(42)


@pytest.mark.parametrize('kind', ['text', 'nested', 'integer'])
async def test_unsafe_metadata_fails_without_broker_data_in_error(kind):
    collector = BoundedExecutionCollector(42, max_text=8)
    contract, fill = Contract(), execution()
    if kind == 'text':
        fill.execId = 'sensitive broker value'
    elif kind == 'nested':
        contract.comboLegs = [object()]
    else:
        contract.conId = 1 << 1000
    collector.on_execution(42, contract, fill)
    with pytest.raises(TradingConnectionError, match='safe bounds') as exc:
        await collector.future
    assert 'sensitive' not in str(exc.value)


async def test_rejects_combo_metadata_above_leg_bound():
    collector = BoundedExecutionCollector(42)
    contract = Contract(secType='BAG')
    contract.comboLegs = [ComboLeg() for _ in range(101)]
    collector.on_execution(42, contract, execution())
    with pytest.raises(TradingConnectionError, match='safe bounds'):
        await collector.future


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
async def test_non_finite_execution_metadata_is_rejected(value):
    collector = BoundedExecutionCollector(42)
    fill = execution()
    fill.avgPrice = value
    collector.on_execution(42, Contract(), fill)
    with pytest.raises(TradingConnectionError, match='safe bounds'):
        await collector.future


async def test_error_correlation_and_cancel_ignore_late_callbacks():
    collector = BoundedExecutionCollector(42)
    collector.on_error(99, 200, 'other', None)
    assert not collector.future.done()
    collector.on_error(42, 200, 'private broker message', None)
    with pytest.raises(TradingConnectionError) as exc:
        await collector.future
    assert 'private' not in str(exc.value)
    cancelled = BoundedExecutionCollector(43)
    cancelled.future.cancel()
    cancelled.on_execution(43, Contract(), execution())
    cancelled.on_end(43)
    assert cancelled.future.cancelled()


async def test_completed_order_collector_keeps_only_bounded_identity_fields():
    collector = BoundedCompletedOrderCollector(limit=1)
    contract = Contract(conId=123, symbol="ABC")
    order = Order(orderId=7, permId=70, clientId=1, account="DU1", orderRef="opaque-ref")
    state = OrderState(completedStatus="Filled")
    collector.on_completed(contract, order, state)
    order.orderRef = "mutated"
    collector.on_end()
    result = await collector.future
    assert len(result.orders) == 1
    assert result.orders[0].order_reference == "opaque-ref"
    assert result.orders[0].account == "DU1" and result.orders[0].status == "Filled"
    assert result.orders[0].contract_id == 123
    assert "DU1" not in repr(result.orders[0])
    assert "opaque-ref" not in repr(result.orders[0])


async def test_completed_order_collector_fails_closed_on_unbounded_identity():
    collector = BoundedCompletedOrderCollector(max_text=8)
    collector.on_completed(Contract(conId=1), Order(account="DU1", orderRef="too-long-reference"), OrderState())
    with pytest.raises(TradingConnectionError, match="safe bounds"):
        await collector.future


async def test_completed_order_collector_ignores_notices_and_other_requests():
    collector = BoundedCompletedOrderCollector()
    for code in (2104, 2106, 2158, 2103, 2105, 2157):
        collector.on_error(-1, code, 'farm status', None)
    collector.on_error(42, 200, 'execution request error', None)
    assert not collector.future.done()
    collector.on_completed(Contract(conId=1), Order(orderId=7, permId=70, clientId=1, account="DU1"),
                           OrderState(completedStatus="Filled"))
    collector.on_end()
    result = await collector.future
    assert len(result.orders) == 1


async def test_completed_order_collector_fails_on_connection_errors():
    collector = BoundedCompletedOrderCollector()
    collector.on_error(-1, 1100, 'private connectivity text', None)
    with pytest.raises(TradingConnectionError, match="completed-order snapshot") as exc:
        await collector.future
    assert 'private' not in str(exc.value)


class FakeBroker:
    def __init__(self, mode='success'):
        self.mode = mode
        self.library = IB()
        self.wrapper = self.library.wrapper
        self.decoder = self.library.client.decoder
        self.errorEvent = Event()
        self.client = self
        self.conn = SimpleNamespace(hasData=Event())
        self.conn.hasData.connect(self._onSocketHasData)
        self._data = b''
        self.disconnected = False
        self.request = None
        self.completed_request = None

    async def connectAsync(self, host, port, client_id, timeout):
        self.connected = (host, port, client_id)

    def getAccounts(self):
        return ['DU1']

    def managedAccounts(self):
        return ['DU1']

    def getReqId(self):
        return 42

    def serverVersion(self):
        return 178

    def isReady(self):
        return True

    def reqExecutions(self, request_id, query):
        self.request = (request_id, query.acctCode, query.time)
        if self.mode == 'success':
            self.wrapper.execDetails(request_id, Contract(symbol='ABC'), execution())
            self.wrapper.execDetailsEnd(request_id)
        elif self.mode == 'error':
            self.errorEvent.emit(request_id, 200, 'private detail', None)
        elif self.mode in ('decoder', 'malformed'):
            frame = self.decoder._protoDispatch[11].protoClass(reqId=request_id)
            frame.contract.conId = 123
            frame.contract.symbol = 'ABC'
            frame.contract.secType = 'STK'
            frame.contract.exchange = 'SMART'
            frame.contract.currency = 'USD'
            frame.contract.localSymbol = 'ABC'
            frame.contract.tradingClass = 'NMS'
            frame.execution.orderId = 10
            frame.execution.execId = 'synthetic.01'
            frame.execution.time = '20261208 12:00:00 UTC'
            frame.execution.acctNumber = 'DU1'
            frame.execution.exchange = 'NYSE'
            frame.execution.side = 'BOT'
            frame.execution.shares = 'invalid-sensitive-quantity' if self.mode == 'malformed' else '2'
            frame.execution.price = 10.5
            frame.execution.permId = 100
            frame.execution.clientId = 1
            frame.execution.cumQty = '2'
            frame.execution.avgPrice = 10.5
            frame.execution.orderRef = 'reference'
            frame.execution.lastLiquidity = 1
            self.decoder.processProtoBuf(11, frame.SerializeToString())
            end_frame = self.decoder._protoDispatch[55].protoClass(reqId=request_id)
            self.decoder.processProtoBuf(55, end_frame.SerializeToString())

    def reqCompletedOrders(self, api_only):
        self.completed_request = api_only
        if self.mode == 'success':
            self.wrapper.completedOrder(Contract(conId=456, symbol='XYZ'),
                Order(orderId=22, permId=222, clientId=1, account='DU1', orderRef='completed-ref'),
                OrderState(completedStatus='Cancelled'))
            self.wrapper.completedOrdersEnd()
        elif self.mode == 'decoder':
            frame = self.decoder._protoDispatch[101].protoClass()
            frame.contract.conId = 456
            frame.contract.symbol = 'XYZ'
            frame.contract.secType = 'STK'
            frame.contract.currency = 'USD'
            frame.order.orderId = 22
            frame.order.permId = 222
            frame.order.clientId = 1
            frame.order.account = 'DU1'
            frame.order.orderRef = 'completed-ref'
            frame.orderState.completedStatus = 'Cancelled'
            self.decoder.processProtoBuf(101, frame.SerializeToString())
            end_frame = self.decoder._protoDispatch[102].protoClass()
            self.decoder.processProtoBuf(102, end_frame.SerializeToString())

    def disconnect(self):
        self.disconnected = True

    def _onSocketHasData(self, data):
        self._data += data


async def test_isolated_observation_uses_account_filter_and_disconnects():
    broker = FakeBroker()
    result, revision_supported = await observe_isolated_executions(
        host='127.0.0.1', port=7497, client_id=50, account='DU1', timeout=1, broker_factory=lambda: broker)
    assert broker.connected == ('127.0.0.1', 7497, 50)
    assert broker.request[:2] == (42, 'DU1')
    assert len(broker.request[2]) == 17 and broker.request[2][8] == '-'
    assert broker.disconnected and revision_supported and len(result.fills) == 1


def test_execution_history_filter_is_seven_days_and_utc():
    now = datetime(2026, 12, 10, 12, 30, tzinfo=UTC)
    assert _execution_history_start_utc(now) == datetime(2026, 12, 3, 12, 30, tzinfo=UTC)
    with pytest.raises(ValueError, match='aware timestamp'):
        _execution_history_start_utc(datetime(2026, 12, 10, 12, 30))


async def test_nonempty_execution_uses_real_library_decoder_without_cache_mutation():
    broker = FakeBroker('decoder')
    library = IB()
    broker.wrapper, broker.decoder = library.wrapper, library.client.decoder
    broker.decoder.serverVersion = 178
    result, revision_supported = await observe_isolated_executions(
        host='127.0.0.1', port=7497, client_id=50, account='DU1', timeout=1, broker_factory=lambda: broker)
    assert broker.disconnected and revision_supported and not result.truncated
    row = result.fills[0]
    assert row.contract.conId == 123 and row.contract.symbol == 'ABC'
    assert row.execution.execId == 'synthetic.01' and row.execution.shares == 2 and row.execution.price == 10.5
    assert row.execution.pendingPriceRevision is False and not library.wrapper.fills


@pytest.mark.parametrize('mode', ['success', 'decoder'])
async def test_optional_completed_orders_are_bounded_and_api_only(mode):
    broker = FakeBroker(mode)
    library = IB()
    broker.wrapper, broker.decoder = library.wrapper, library.client.decoder
    broker.decoder.serverVersion = 178
    result, _ = await observe_isolated_executions(host='127.0.0.1', port=7497, client_id=50,
        account='DU1', timeout=1, broker_factory=lambda: broker, include_completed_orders=True)
    assert broker.completed_request is True and broker.disconnected
    assert len(result.completed_orders) == 1
    row = result.completed_orders[0]
    assert row.account == 'DU1' and row.order_reference == 'completed-ref'
    assert row.order_id == 22 and row.permanent_id == 222 and row.contract_id == 456
    assert row.status == 'Cancelled' and not result.completed_orders_truncated
    assert not library.wrapper.trades and not library.wrapper.permId2Trade


async def test_malformed_execution_fails_even_if_end_follows(caplog):
    broker = FakeBroker('malformed')
    library = IB()
    broker.wrapper, broker.decoder = library.wrapper, library.client.decoder
    broker.decoder.serverVersion = 178
    with pytest.raises(TradingConnectionError, match='could not be decoded') as exc:
        await observe_isolated_executions(host='127.0.0.1', port=7497, client_id=50,
                                         account='DU1', timeout=1, broker_factory=lambda: broker)
    assert broker.disconnected and 'invalid-sensitive-quantity' not in str(exc.value)
    assert 'invalid-sensitive-quantity' not in caplog.text


@pytest.mark.parametrize('mode', ['timeout', 'error', 'account'])
async def test_isolated_observation_disconnects_on_failure(mode):
    broker = FakeBroker(mode)
    expected = asyncio.TimeoutError if mode == 'timeout' else TradingConnectionError
    with pytest.raises(expected):
        await observe_isolated_executions(host='127.0.0.1', port=7497, client_id=50,
            account='OTHER' if mode == 'account' else 'DU1', timeout=0.01, broker_factory=lambda: broker)
    assert broker.disconnected


async def test_isolated_observation_disconnects_on_cancellation():
    broker = FakeBroker('timeout')
    task = asyncio.create_task(observe_isolated_executions(
        host='127.0.0.1', port=7497, client_id=50, account='DU1', timeout=1, broker_factory=lambda: broker))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert broker.disconnected


async def test_changed_secondary_managed_accounts_are_rejected():
    broker = FakeBroker()
    calls = 0
    def managed():
        nonlocal calls
        calls += 1
        return ['DU1'] if calls == 1 else ['DU2']
    broker.managedAccounts = managed
    with pytest.raises(TradingConnectionError, match='session changed'):
        await observe_isolated_executions(host='127.0.0.1', port=7497, client_id=50,
                                         account='DU1', timeout=1, broker_factory=lambda: broker)
    assert broker.disconnected


def test_wire_limit_rejects_fragmented_oversize_header_before_payload():
    broker = FakeBroker()
    violations = []
    _install_wire_limit(broker, lambda: violations.append(True))
    header = struct.pack('>I', 65537)
    broker.conn.hasData.emit(header[:2])
    assert not broker.disconnected
    broker.conn.hasData.emit(header[2:])
    assert violations == [True] and broker.disconnected and len(broker._data) == 2


def test_wire_limit_rejects_oversized_batch_and_accepts_small_data():
    broker = FakeBroker()
    violations = []
    _install_wire_limit(broker, lambda: violations.append(True))
    broker.conn.hasData.emit(struct.pack('>I', 3) + b'abc')
    assert not broker.disconnected
    broker.conn.hasData.emit(b'x' * 65541)
    assert broker.disconnected and violations == [True]


async def test_dedicated_wrapper_disconnect_does_not_emit_global_error():
    broker = FakeBroker('timeout')
    broker.wrapper = IB().wrapper
    other = IB()
    other.wrapper.fills['existing'] = object()
    global_errors = []
    def on_global_error(error):
        global_errors.append(error)
    globalErrorEvent.connect(on_global_error)
    try:
        task = asyncio.create_task(observe_isolated_executions(host='127.0.0.1', port=1,
            client_id=50, account='DU1', timeout=1, broker_factory=lambda: broker))
        for _ in range(20):
            if broker.request is not None:
                break
            await asyncio.sleep(0)
        assert broker.request is not None
        broker.wrapper.connectionClosed()
        with pytest.raises(TradingConnectionError, match='connection closed'):
            await task
        assert global_errors == [] and 'existing' in other.wrapper.fills and broker.disconnected
    finally:
        globalErrorEvent.disconnect(on_global_error)
