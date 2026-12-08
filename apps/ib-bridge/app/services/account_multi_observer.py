"""Request-scoped Paper account updates; not a trading or completeness gate.

The pinned ib_async wrapper normally loses request IDs in its shared cache.
Owned request IDs are retained for this client object's lifetime to discard
late callbacks, including after reconnect. No values are logged here.
"""
import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from ib_async import AccountValue

from app.core.errors import TradingConnectionError, TradingValidationError

MAX_ROWS = 2048
MAX_OWNED_REQUESTS = 4096


@dataclass(frozen=True)
class AccountMultiObservation:
    account: str = field(repr=False)
    rows: tuple[AccountValue, ...] = field(repr=False)
    session_generation: int
    observer_session_id: str = field(repr=False)
    request_id: int
    ledger_only: bool
    observed_at: datetime
    ready_marker_seen: bool
    completeness_verified: bool = False
    broker_value_freshness_verified: bool = False
    authorizes_execution: bool = False


class AccountMultiObserver:
    def __init__(self, client):
        self.client = client
        self.ib = client.ib
        self.lock = asyncio.Lock()
        self.observer_session_id = uuid4().hex
        self.owned = {}
        self.poisoned_generation = None
        self.original_row = self.ib.wrapper.accountUpdateMulti
        self.original_end = self.ib.wrapper.accountUpdateMultiEnd
        self.ib.wrapper.accountUpdateMulti = self._on_row
        self.ib.wrapper.accountUpdateMultiEnd = self._on_end

    def _hooks_intact(self):
        return (self.client.ib is self.ib
                and self.ib.wrapper.accountUpdateMulti == self._on_row
                and self.ib.wrapper.accountUpdateMultiEnd == self._on_end)

    def _on_row(self, req_id, account, model, tag, value, currency):
        if req_id not in self.owned:
            self.original_row(req_id, account, model, tag, value, currency)
            return
        state = self.owned[req_id]
        if state is None or state['ended']:
            return
        if (self.client._session_generation != state['generation'] or account != state['account'] or model != ''
                or not isinstance(tag, str) or not tag or not isinstance(value, str) or not isinstance(currency, str)):
            state['invalid'] = True
            return
        if tag == 'accountReady':
            state['ready_seen'] = True
            if value.strip().lower() not in {'true', '1'}:
                state['invalid'] = True
        if len(state['rows']) >= MAX_ROWS:
            state['invalid'] = True
            return
        state['rows'].append(AccountValue(account, tag, value, currency, model))

    def _on_end(self, req_id):
        if req_id not in self.owned:
            self.original_end(req_id)
            return
        state = self.owned[req_id]
        if state is None or state['ended'] or self.client._session_generation != state['generation']:
            return
        state['ended'] = True
        self.original_end(req_id)

    async def observe(self, *, account: str, ledger_only: bool) -> AccountMultiObservation:
        if (not isinstance(account, str) or not account.startswith('DU') or account != account.strip()
                or type(ledger_only) is not bool
                or (self.client._settings.ib_paper_account and self.client._settings.ib_paper_account != account)):
            raise TradingValidationError('A selected Paper account and explicit account-update mode are required')
        async with self.lock:
            try:
                await asyncio.wait_for(self.client.ensure_connected(),
                                       timeout=self.client._settings.ib_request_timeout_seconds)
            except TimeoutError:
                raise TradingConnectionError('Account observation connection timed out') from None
            generation = self.client._session_generation
            if not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
                raise TradingConnectionError('A valid Paper session generation is required')
            if self.poisoned_generation == generation:
                raise TradingConnectionError('Account observation requires a broker reconnect')
            if not self._hooks_intact():
                raise TradingConnectionError('Account observation callbacks changed')
            try:
                accounts = list(await asyncio.wait_for(self.client.managed_accounts(),
                                                       timeout=self.client._settings.ib_request_timeout_seconds))
            except TimeoutError:
                raise TradingConnectionError('Account observation selection timed out') from None
            if (accounts != [account] or not self.client.is_connected() or self.client.connected_mode != 'paper'
                    or self.client._session_generation != generation):
                raise TradingValidationError('A sole stable Paper account is required')
            if len(self.owned) >= MAX_OWNED_REQUESTS:
                raise TradingConnectionError('Account observation ID limit reached; create a new client')
            req_id = self.ib.client.getReqId()
            if (not isinstance(req_id, int) or isinstance(req_id, bool) or req_id <= 0 or req_id in self.owned
                    or req_id in self.ib.wrapper._futures or req_id in self.ib.wrapper._results):
                raise TradingConnectionError('Invalid, reused, or conflicting account observation request identity')
            state = {'account': account, 'generation': generation, 'rows': [], 'ended': False,
                     'invalid': False, 'ready_seen': False}
            self.owned[req_id] = state
            errors = []
            def on_error(callback_id, _code, _message, _contract):
                if callback_id == req_id:
                    errors.append(True)
            self.ib.errorEvent.connect(on_error)
            sent = False
            future = None
            try:
                future = self.ib.wrapper.startReq(req_id)
                sent = True
                self.ib.client.reqAccountUpdatesMulti(req_id, account, '', ledger_only)
                await asyncio.wait_for(future, timeout=self.client._settings.ib_request_timeout_seconds)
                if errors or state['invalid'] or not self._hooks_intact():
                    raise TradingConnectionError('Account observation failed or was ambiguous')
                accounts_after = list(await asyncio.wait_for(self.client.managed_accounts(),
                                                            timeout=self.client._settings.ib_request_timeout_seconds))
                if (not self.client.is_connected() or self.client.connected_mode != 'paper'
                        or self.client._session_generation != generation or accounts_after != accounts
                        or not self._hooks_intact() or errors or state['invalid']):
                    raise TradingConnectionError('Paper account or session changed during account observation')
                return AccountMultiObservation(account=account, rows=tuple(state['rows']),
                    session_generation=generation, observer_session_id=self.observer_session_id, request_id=req_id,
                    ledger_only=ledger_only, observed_at=datetime.now(UTC),
                    ready_marker_seen=state['ready_seen'])
            except asyncio.CancelledError:
                raise
            except (TradingConnectionError, TradingValidationError):
                raise
            except Exception:
                raise TradingConnectionError('Account observation failed') from None
            finally:
                self.owned[req_id] = None
                # Only retire our own pending future; a late end callback is ignored.
                if future is not None and self.ib.wrapper._futures.get(req_id) is future:
                    self.ib.wrapper._endReq(req_id)
                try:
                    if sent and self.client.is_connected():
                        self.ib.client.cancelAccountUpdatesMulti(req_id)
                except Exception:
                    self.poisoned_generation = generation
                    raise TradingConnectionError('Account observation cancellation failed; reconnect before retrying') from None
                finally:
                    self.ib.errorEvent.disconnect(on_error)
