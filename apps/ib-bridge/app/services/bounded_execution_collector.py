"""Bounded execution callbacks for a disposable, dedicated broker connection.

This collector must never be attached to the application's shared IB wrapper:
it intentionally does not populate ib_async's shared fills or trade caches.
"""

import asyncio
import copy
import math
import struct
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from ib_async import (
    ComboLeg,
    CommissionReport,
    Contract,
    DeltaNeutralContract,
    Execution,
    ExecutionFilter,
    Fill,
    IB,
    Order,
    OrderState,
)

from app.core.errors import TradingConnectionError
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard


_MAX_WIRE_BUFFER = 65540
_MAX_COMBO_LEGS = 100
_MAX_METADATA_ITEMS = 2048
_MAX_RECORD_TEXT = 8192
_BOUNDED_DATACLASSES = (Contract, ComboLeg, DeltaNeutralContract, Execution)
_EXECUTION_LOOKBACK_DAYS = 7


def _execution_history_start_utc(now: datetime | None = None) -> datetime:
    """Return the UTC lower bound for an IBKR filter bounded to seven days."""
    now = datetime.now(UTC) if now is None else now
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Execution history filter requires an aware timestamp")
    start = now.astimezone(UTC) - timedelta(days=_EXECUTION_LOOKBACK_DAYS)
    return start


def _install_wire_limit(client, on_violation) -> None:
    """Limit the private ib_async input buffer on a disposable client only.

    A large batch of otherwise valid frames can be rejected; this is preferable
    to allocating an unbounded buffer. The transport already allocated `data`.
    """
    original = client._onSocketHasData
    client.conn.hasData.disconnect(original)

    def receive(data):
        buffered = client._data
        prefix = (buffered[:4] + data[:max(0, 4 - len(buffered))])[:4]
        if (len(buffered) + len(data) > _MAX_WIRE_BUFFER
                or len(prefix) == 4 and struct.unpack(">I", prefix)[0] > _MAX_WIRE_BUFFER - 4):
            on_violation()
            client.disconnect()
            return
        original(data)

    client.conn.hasData.connect(receive, keep_ref=True)


@dataclass(frozen=True)
class BoundedExecutions:
    fills: tuple[Fill, ...]
    observed_at_least: int
    truncated: bool
    requested_since: datetime | None = None
    completed_orders: tuple["CompletedOrderRecord", ...] = ()
    completed_orders_observed_at_least: int = 0
    completed_orders_truncated: bool = False


@dataclass(frozen=True)
class CompletedOrderRecord:
    """Minimal completed-order identity; never retain arbitrary broker payloads."""

    account: str = field(repr=False)
    order_id: int
    permanent_id: int
    client_id: int
    order_reference: str = field(repr=False)
    contract_id: int
    status: str


@dataclass(frozen=True)
class BoundedCompletedOrders:
    orders: tuple[CompletedOrderRecord, ...]
    observed_at_least: int
    truncated: bool


class BoundedCompletedOrderCollector:
    """Project completed-order callbacks to bounded, non-sensitive identity fields."""

    def __init__(self, *, limit: int = 2000, max_text: int = 1024):
        if type(limit) is not int or not 1 <= limit <= 2000 or type(max_text) is not int or not 1 <= max_text <= 1024:
            raise ValueError("Invalid completed-order collector limit")
        self.limit = limit
        self.max_text = max_text
        self._rows: list[CompletedOrderRecord] = []
        self.future: asyncio.Future[BoundedCompletedOrders] = asyncio.get_running_loop().create_future()

    def on_completed(self, contract: Contract, order: Order, state: OrderState) -> None:
        if self.future.done():
            return
        if len(self._rows) == self.limit:
            self.future.set_result(BoundedCompletedOrders(tuple(self._rows), self.limit + 1, True))
            return
        try:
            if type(contract) is not Contract or type(order) is not Order or type(state) is not OrderState:
                raise ValueError
            account, reference = order.account, order.orderRef
            status = state.completedStatus or state.status
            ints = (order.orderId, order.permId, order.clientId, contract.conId)
            if (not isinstance(account, str) or not account.strip() or len(account) > self.max_text
                    or not isinstance(reference, str) or len(reference) > self.max_text
                    or not isinstance(status, str) or len(status) > self.max_text
                    or any(type(value) is not int or value < 0 or value.bit_length() > 63 for value in ints)):
                raise ValueError
            self._rows.append(CompletedOrderRecord(account, order.orderId, order.permId,
                                                   order.clientId, reference, contract.conId, status))
        except Exception:
            self.future.set_exception(TradingConnectionError("Broker completed-order metadata exceeds safe bounds"))

    def on_end(self) -> None:
        if not self.future.done():
            self.future.set_result(BoundedCompletedOrders(tuple(self._rows), len(self._rows), False))

    def on_error(self, request_id: int, code: int, _message: str, _contract: object) -> None:
        # reqCompletedOrders has no request ID, so its errors arrive with -1.
        # Errors for other request IDs (the execution request shares this
        # connection) are not ours, and 2100-2199 are notices such as the
        # 2104/2106/2158 farm-status lines TWS sends after every connect.
        if request_id != -1 or 2100 <= code < 2200:
            return
        if not self.future.done():
            self.future.set_exception(TradingConnectionError("Broker rejected the completed-order snapshot request"))

    def valid_completed_proto(self, proto) -> bool:
        try:
            if not all(proto.HasField(name) for name in ("contract", "order", "orderState")):
                return False
            items = chars = 0
            stack = [(proto, 0)]
            while stack:
                message, depth = stack.pop()
                items += 1
                if items > _MAX_METADATA_ITEMS or depth > 8:
                    return False
                for descriptor, value in message.ListFields():
                    if descriptor.is_repeated:
                        if len(value) > _MAX_METADATA_ITEMS:
                            return False
                        if descriptor.message_type is not None:
                            stack.extend((item, depth + 1) for item in value)
                        elif descriptor.type == descriptor.TYPE_STRING:
                            if any(len(item) > self.max_text for item in value):
                                return False
                            chars += sum(map(len, value))
                        continue
                    if descriptor.message_type is not None:
                        stack.append((value, depth + 1))
                    elif descriptor.type == descriptor.TYPE_STRING:
                        if len(value) > self.max_text:
                            return False
                        chars += len(value)
                    elif descriptor.type in (descriptor.TYPE_DOUBLE, descriptor.TYPE_FLOAT) and not math.isfinite(value):
                        return False
                    elif descriptor.type in (descriptor.TYPE_INT32, descriptor.TYPE_INT64,
                                             descriptor.TYPE_UINT32, descriptor.TYPE_UINT64,
                                             descriptor.TYPE_SINT32, descriptor.TYPE_SINT64) and value.bit_length() > 63:
                        return False
                    if chars > _MAX_RECORD_TEXT:
                        return False
            return True
        except Exception:
            return False

    @staticmethod
    def valid_completed_end_proto(proto) -> bool:
        return not proto.ListFields()


class BoundedExecutionCollector:
    """Collect one request without mutating any ib_async caches.

    The owner must disconnect the dedicated connection immediately after the
    future completes, times out, or is cancelled. This is not safe on a shared
    connection because unrelated live execution callbacks are ignored.
    """

    def __init__(self, request_id: int, *, limit: int = 2000, max_text: int = 1024,
                 requested_since: datetime | None = None):
        if type(request_id) is not int or request_id < 0 or type(limit) is not int or not 1 <= limit <= 2000:
            raise ValueError("Invalid execution collector request or limit")
        if type(max_text) is not int or not 1 <= max_text <= 1024:
            raise ValueError("Invalid execution collector text limit")
        if requested_since is not None and (requested_since.tzinfo is None or requested_since.utcoffset() is None):
            raise ValueError("Execution history filter requires an aware timestamp")
        self.request_id = request_id
        self.limit = limit
        self.max_text = max_text
        self.requested_since = requested_since
        self._rows: list[Fill] = []
        self.future: asyncio.Future[BoundedExecutions] = asyncio.get_running_loop().create_future()

    def _check_fields(self, obj: object) -> None:
        stack = [(obj, 0)]
        item_count = 0
        text_count = 0
        while stack:
            value, depth = stack.pop()
            item_count += 1
            if item_count > _MAX_METADATA_ITEMS or depth > 4:
                raise ValueError("Execution metadata exceeds safe bounds")
            if value is None or type(value) is bool or type(value) is datetime:
                continue
            if type(value) is str:
                if len(value) > self.max_text:
                    raise ValueError("Oversized execution metadata")
                text_count += len(value)
                if text_count > _MAX_RECORD_TEXT:
                    raise ValueError("Oversized execution record")
                continue
            if type(value) is int:
                if value.bit_length() > 128:
                    raise ValueError("Oversized execution integer")
                continue
            if isinstance(value, Decimal):
                if not value.is_finite():
                    raise ValueError("Non-finite execution metadata")
                continue
            if type(value) is float:
                if not math.isfinite(value):
                    raise ValueError("Non-finite execution metadata")
                continue
            if type(value) is list:
                if len(value) > _MAX_COMBO_LEGS:
                    raise ValueError("Too many execution contract legs")
                stack.extend((item, depth + 1) for item in value)
                continue
            if type(value) in _BOUNDED_DATACLASSES:
                stack.extend((getattr(value, field.name), depth + 1) for field in fields(value))
                continue
            raise ValueError("Unexpected execution metadata type")

    def on_execution(self, request_id: int, contract: Contract, execution: Execution) -> None:
        if request_id != self.request_id or self.future.done():
            return
        if len(self._rows) == self.limit:
            self.future.set_result(BoundedExecutions(tuple(self._rows), self.limit + 1, True, self.requested_since))
            return
        try:
            # Accept only the IB dataclasses used by execution contracts. Their
            # nested combo and delta-neutral metadata is copied only after the
            # recursive item, text, depth and leg limits pass.
            if type(contract) is not Contract or type(execution) is not Execution:
                raise ValueError("Unexpected execution metadata")
            self._check_fields(contract)
            self._check_fields(execution)
            if not isinstance(execution.time, datetime):
                raise ValueError("Invalid execution time")
            saved_contract = copy.copy(contract)
            saved_contract.comboLegs = [copy.copy(leg) for leg in contract.comboLegs]
            if contract.deltaNeutralContract is not None:
                saved_contract.deltaNeutralContract = copy.copy(contract.deltaNeutralContract)
            self._rows.append(Fill(saved_contract, copy.copy(execution), CommissionReport(), execution.time))
        except Exception:
            self.future.set_exception(TradingConnectionError("Broker execution metadata exceeds safe bounds"))

    def on_end(self, request_id: int) -> None:
        if request_id == self.request_id and not self.future.done():
            self.future.set_result(BoundedExecutions(tuple(self._rows), len(self._rows), False, self.requested_since))

    def on_error(self, request_id: int, _code: int, _message: str, _contract: object) -> None:
        if request_id == self.request_id and not self.future.done():
            self.future.set_exception(TradingConnectionError("Broker rejected the execution snapshot request"))

    def valid_execution_proto(self, proto) -> bool:
        if (not proto.HasField("reqId") or proto.reqId != self.request_id
                or not proto.HasField("contract") or not proto.HasField("execution")):
            return False
        stack = [(proto, 0)]
        items = 0
        chars = 0
        while stack:
            message, depth = stack.pop()
            items += 1
            if items > _MAX_METADATA_ITEMS or depth > 8:
                return False
            for descriptor, value in message.ListFields():
                if descriptor.is_repeated:
                    if (descriptor.name == "comboLegs" and len(value) > _MAX_COMBO_LEGS
                            or len(value) > _MAX_METADATA_ITEMS):
                        return False
                    if descriptor.message_type is not None:
                        stack.extend((item, depth + 1) for item in value)
                    elif descriptor.type == descriptor.TYPE_STRING:
                        for item in value:
                            if len(item) > self.max_text:
                                return False
                            chars += len(item)
                    continue
                if descriptor.message_type is not None:
                    stack.append((value, depth + 1))
                elif descriptor.type == descriptor.TYPE_STRING:
                    if len(value) > self.max_text:
                        return False
                    if descriptor.name in ("shares", "cumQty"):
                        try:
                            if not Decimal(value).is_finite():
                                return False
                        except Exception:
                            return False
                    chars += len(value)
                elif descriptor.type in (descriptor.TYPE_DOUBLE, descriptor.TYPE_FLOAT):
                    if not math.isfinite(value):
                        return False
                elif descriptor.type in (descriptor.TYPE_INT32, descriptor.TYPE_INT64,
                                         descriptor.TYPE_UINT32, descriptor.TYPE_UINT64,
                                         descriptor.TYPE_SINT32, descriptor.TYPE_SINT64):
                    if value.bit_length() > 128:
                        return False
                if chars > _MAX_RECORD_TEXT:
                    return False
        return True


async def observe_isolated_executions(*, host: str, port: int, client_id: int, account: str,
                                      timeout: float, broker_factory=IB,
                                      include_completed_orders: bool = False) -> tuple[BoundedExecutions, bool]:
    """Read one bounded snapshot over a fresh connection and then disconnect.

    The caller must select a nonzero client ID reserved for observations and
    separately verify the originating session and account before and after.
    This function never sends orders or subscribes to live market data.
    """
    if (type(client_id) is not int or not 0 < client_id < 2147483647 or not isinstance(account, str)
            or not account.strip() or len(account) > 1024):
        raise ValueError("A nonzero client ID and account are required")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 300:
        raise ValueError("A finite bounded timeout is required")
    if type(include_completed_orders) is not bool:
        raise ValueError("include_completed_orders must be a boolean")
    broker = broker_factory()
    collector = None
    completed_collector = None
    try:
        # Only this short-lived wrapper is modified. The standard wrapper emits
        # a process-wide globalErrorEvent on an unexpected disconnect, which
        # could cancel unrelated synchronous ib_async operations.
        def connection_closed():
            if collector is not None and not collector.future.done():
                collector.future.set_exception(TradingConnectionError("Isolated broker connection closed"))
            if completed_collector is not None and not completed_collector.future.done():
                completed_collector.future.set_exception(TradingConnectionError("Isolated broker connection closed"))
            broker.wrapper.reset()

        def wire_violation():
            if collector is not None and not collector.future.done():
                collector.future.set_exception(TradingConnectionError("Isolated broker message exceeds safe bounds"))
            if completed_collector is not None and not completed_collector.future.done():
                completed_collector.future.set_exception(TradingConnectionError("Isolated broker message exceeds safe bounds"))

        broker.wrapper.connectionClosed = connection_closed
        _install_wire_limit(broker.client, wire_violation)
        # Use the low-level handshake: IB.connectAsync additionally starts
        # positions, account and possibly unbounded execution sync requests.
        await asyncio.wait_for(broker.client.connectAsync(host, port, client_id, timeout), timeout=timeout)
        accounts = tuple(broker.client.getAccounts())
        if (not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts)
                or len(set(accounts)) != len(accounts) or account not in accounts
                or tuple(broker.managedAccounts()) != accounts):
            raise TradingConnectionError("Observation account is not available on the isolated connection")
        request_id = broker.client.getReqId()
        requested_since = _execution_history_start_utc()
        collector = BoundedExecutionCollector(request_id, requested_since=requested_since)
        broker.wrapper.execDetails = collector.on_execution
        broker.wrapper.execDetailsEnd = collector.on_end
        validators = {11: collector.valid_execution_proto}
        message_ids = [11]
        if include_completed_orders:
            completed_collector = BoundedCompletedOrderCollector()
            broker.wrapper.completedOrder = completed_collector.on_completed
            broker.wrapper.completedOrdersEnd = completed_collector.on_end
            validators.update({
                101: completed_collector.valid_completed_proto,
                102: completed_collector.valid_completed_end_proto,
            })
            message_ids.extend((101, 102))
        decoder_guard = ProtobufDecoderGuard(
            broker.client.decoder, tuple(message_ids), validators=validators,
            max_payload_bytes={message_id: _MAX_WIRE_BUFFER - 4 for message_id in message_ids},
        )
        broker.errorEvent.connect(collector.on_error)
        if completed_collector is not None:
            broker.errorEvent.connect(completed_collector.on_error)
        broker.client.reqExecutions(
            request_id,
            ExecutionFilter(acctCode=account, time=requested_since.strftime("%Y%m%d-%H:%M:%S")),
        )
        if completed_collector is not None:
            broker.client.reqCompletedOrders(True)
            execution_result, completed_result = await asyncio.wait_for(
                asyncio.gather(collector.future, completed_collector.future), timeout=timeout)
            result = BoundedExecutions(execution_result.fills, execution_result.observed_at_least,
                                       execution_result.truncated, execution_result.requested_since,
                                       completed_result.orders, completed_result.observed_at_least,
                                       completed_result.truncated)
        else:
            result = await asyncio.wait_for(collector.future, timeout=timeout)
        if decoder_guard.failed or not decoder_guard.intact():
            raise TradingConnectionError("Broker execution message could not be decoded")
        if (not broker.client.isReady() or tuple(broker.client.getAccounts()) != accounts
                or tuple(broker.managedAccounts()) != accounts):
            raise TradingConnectionError("Isolated broker session changed during execution observation")
        version = broker.client.serverVersion()
        return result, type(version) is int and version >= 178
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        raise
    except TradingConnectionError:
        raise
    except Exception:
        raise TradingConnectionError("Isolated broker execution observation failed") from None
    finally:
        try:
            if collector is not None:
                broker.errorEvent.disconnect(collector.on_error)
                if not collector.future.done():
                    collector.future.cancel()
            if completed_collector is not None:
                broker.errorEvent.disconnect(completed_collector.on_error)
                if not completed_collector.future.done():
                    completed_collector.future.cancel()
        finally:
            if collector is not None and 'decoder_guard' in locals():
                decoder_guard.restore()
            broker.client.disconnect()
