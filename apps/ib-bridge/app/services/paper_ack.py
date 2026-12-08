"""Observe broker status callbacks; local PendingSubmit is not an acknowledgement."""
import asyncio

from app.core.errors import TradingValidationError


class PaperAcknowledgements:
    def __init__(self, client, binding):
        self.client = client
        self.binding = binding
        self.seen = set()
        self.changed = asyncio.Event()

    def __enter__(self):
        self.client.ib.orderStatusEvent += self._on_status
        return self

    def __exit__(self, *_):
        self.client.ib.orderStatusEvent -= self._on_status

    def _on_status(self, trade):
        order, contract = trade.order, trade.contract
        if trade.orderStatus.status in {'PreSubmitted', 'Submitted', 'Filled'}:
            self.seen.add((order.orderId, order.account, order.orderRef, contract.conId))
            self.changed.set()

    async def wait(self, trades, expected_con_id, expected_reference, timeout):
        expected = set()
        for index, trade in enumerate(trades):
            order = trade.order
            item = (order.orderId, self.binding[1], f'{expected_reference}-{index}', expected_con_id)
            if (order.orderId <= 0 or order.account != item[1] or order.orderRef != item[2]
                    or trade.contract.conId != expected_con_id):
                raise TradingValidationError('Order identity is uncertain; broker reconciliation is required')
            expected.add(item)
        if not expected or len(expected) != len(trades) or len({item[0] for item in expected}) != len(trades):
            raise TradingValidationError('Order legs are ambiguous; broker reconciliation is required')
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            self.changed.clear()
            try:
                binding = self.client._paper_order_binding()
            except TradingValidationError as exc:
                raise TradingValidationError('Broker session lost before acknowledgement; reconciliation is required') from exc
            if binding != self.binding:
                raise TradingValidationError('Broker session changed before acknowledgement; reconciliation is required')
            if expected <= self.seen:
                return
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TradingValidationError('Broker acknowledgement incomplete; reconciliation is required')
            try:
                await asyncio.wait_for(self.changed.wait(), min(remaining, 0.1))
            except TimeoutError:
                pass
