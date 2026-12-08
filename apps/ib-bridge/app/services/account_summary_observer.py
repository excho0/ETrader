"""Request-scoped IB account-summary observations, not an execution gate.

ib_async's summary cache drops request IDs. This observer intercepts only IDs it
owns, preserving every other callback and discarding late rows for owned IDs.
The hook relies on the pinned ib_async callback interface.
"""
import asyncio
from datetime import UTC, datetime

from ib_async import AccountValue

from app.core.errors import TradingConnectionError, TradingValidationError

MAX_ROWS = 2048
MAX_OWNED_REQUESTS = 4096
TAGS = 'NetLiquidation,GrossPositionValue,BuyingPower,AvailableFunds,TotalCashValue,Cushion'


class AccountSummaryObserver:
    def __init__(self, client):
        self.client = client
        self.ib = client.ib
        self.lock = asyncio.Lock()
        self.generation = None
        self.owned = {}
        self.original = self.ib.wrapper.accountSummary
        self.original_end = self.ib.wrapper.accountSummaryEnd
        self.ib.wrapper.accountSummary = self._on_summary
        self.ib.wrapper.accountSummaryEnd = self._on_end
        self.poisoned_generation = None

    def _hooks_intact(self):
        return (self.client.ib is self.ib
                and self.ib.wrapper.accountSummary == self._on_summary
                and self.ib.wrapper.accountSummaryEnd == self._on_end)

    def _on_summary(self, req_id, account, tag, value, currency):
        # Request IDs may be reused after reconnect; tombstones belong only to
        # the connection on which the original requests were made.
        if self.generation != self.client._session_generation:
            self.owned.clear()
            self.generation = self.client._session_generation
        if req_id not in self.owned:
            self.original(req_id, account, tag, value, currency)
            return
        state = self.owned[req_id]
        if state is not None and not state['ended']:
            if len(state['rows']) >= MAX_ROWS:
                state['overflow'] = True
            else:
                state['rows'].append(AccountValue(account, tag, value, currency, ''))

    def _on_end(self, req_id):
        if self.generation != self.client._session_generation:
            self.owned.clear()
            self.generation = self.client._session_generation
        if req_id not in self.owned:
            self.original_end(req_id)
            return
        state = self.owned[req_id]
        if state is None or state['ended']:
            return
        if self.ib.wrapper._futures.get(req_id) is not state['future']:
            state['invalid'] = True
            self.poisoned_generation = self.client._session_generation
            return
        state['ended'] = True
        self.original_end(req_id)

    async def observe(self, account: str):
        async with self.lock:
            await self.client.ensure_connected()
            generation = self.client._session_generation
            if self.generation != generation:
                self.owned.clear()
                self.generation = generation
            if self.poisoned_generation == generation:
                raise TradingConnectionError('Account summary observation requires a broker reconnect')
            if not self._hooks_intact():
                raise TradingConnectionError('Account summary callbacks changed')
            accounts = list(await self.client.managed_accounts())
            if (not account or accounts != [account] or not self.client.is_connected()
                    or self.client._session_generation != generation):
                raise TradingValidationError('A sole stable broker account is required')
            if len(self.owned) >= MAX_OWNED_REQUESTS:
                raise TradingConnectionError('Account summary observation limit reached; reconnect before retrying')
            req_id = self.ib.client.getReqId()
            if (not isinstance(req_id, int) or isinstance(req_id, bool) or req_id <= 0 or req_id in self.owned
                    or req_id in self.ib.wrapper._futures or req_id in self.ib.wrapper._results):
                raise TradingConnectionError('Invalid broker request identity')
            state = {'rows': [], 'overflow': False, 'ended': False, 'invalid': False, 'future': None}
            self.owned[req_id] = state
            errors = []
            def on_error(callback_id, _code, _message, _contract):
                if callback_id == req_id and not errors:
                    errors.append(True)
            self.ib.errorEvent.connect(on_error)
            sent = False
            future = None
            try:
                future = self.ib.wrapper.startReq(req_id)
                state['future'] = future
                sent = True
                self.ib.client.reqAccountSummary(req_id, 'All', TAGS)
                await asyncio.wait_for(future, timeout=self.client._settings.ib_request_timeout_seconds)
                if errors or state['overflow'] or state['invalid'] or not state['ended'] or not self._hooks_intact():
                    raise TradingConnectionError('Broker account summary failed or exceeded the observation limit')
                if (not self.client.is_connected() or self.client._session_generation != generation
                        or list(await self.client.managed_accounts()) != accounts or not self.client.is_connected()
                        or self.client._session_generation != generation or errors or state['overflow'] or state['invalid']
                        or not self._hooks_intact()):
                    raise TradingConnectionError('Broker session changed during account summary observation')
                return list(state['rows']), datetime.now(UTC)
            except asyncio.CancelledError:
                raise
            except (TradingConnectionError, TradingValidationError):
                raise
            except Exception:
                raise TradingConnectionError('Broker account summary observation failed') from None
            finally:
                # Keep the ID reserved for this session, so a late callback can
                # never leak into ib_async's shared account-summary cache.
                self.owned[req_id] = None
                if future is not None and self.ib.wrapper._futures.get(req_id) is future:
                    self.ib.wrapper._endReq(req_id)
                try:
                    if sent and self.client.is_connected():
                        self.ib.client.cancelAccountSummary(req_id)
                except Exception:
                    self.poisoned_generation = generation
                    raise TradingConnectionError('Account summary cancellation failed; reconnect before retrying') from None
                finally:
                    self.ib.errorEvent.disconnect(on_error)
