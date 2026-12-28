"""Request-scoped Paper account updates; not a trading or completeness gate.

The observer owns request IDs for this client object's lifetime and discards
late callbacks, including after reconnect. No values are logged here.
"""
import asyncio
import math
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from ib_async import AccountValue
from ib_async._requests import ReqIdKey

from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard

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
    account_ready_key_seen: bool
    end_marker_seen: bool = False
    completeness_verified: bool = False
    broker_value_freshness_verified: bool = False
    authorizes_execution: bool = False


class AccountMultiObserver:
    _MESSAGE_ID = 73  # accountUpdateMulti

    def __init__(self, client):
        self.client = client
        self.ib = client.ib
        self.lock = asyncio.Lock()
        self.observer_session_id = uuid4().hex
        self.owned = {}
        self.poisoned_generation = None
        self.original_row = self.ib.wrapper.accountUpdateMulti
        self.original_end = self.ib.wrapper.accountUpdateMultiEnd
        self.decoder = self.ib.client.decoder
        def valid_row(proto):
            fields = (proto.account, proto.modelCode, proto.key, proto.value, proto.currency)
            return (proto.HasField('reqId')
                    and all(proto.HasField(name) for name in ('account', 'key', 'value', 'currency'))
                    and (not proto.HasField('modelCode') or proto.modelCode == '')
                    and 0 <= proto.reqId < 2_147_483_647
                    and all(isinstance(value, str) and len(value) <= 512 for value in fields)
                    and bool(proto.account) and bool(proto.key))
        self.decoder_guard = ProtobufDecoderGuard(
            self.decoder, (self._MESSAGE_ID,), validators={self._MESSAGE_ID: valid_row},
            max_payload_bytes={self._MESSAGE_ID: 16_384},
        )
        self.ib.wrapper.accountUpdateMulti = self._on_row
        self.ib.wrapper.accountUpdateMultiEnd = self._on_end

    def _hooks_intact(self):
        return (self.client.ib is self.ib
                and self.ib.client.decoder is self.decoder
                and self.decoder_guard.intact()
                and not self.decoder_guard.failed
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
        if state is None or state['ended']:
            return
        if self.client._session_generation != state['generation']:
            state['invalid'] = True
            return
        request = self.ib.wrapper.requests.get(ReqIdKey(req_id))
        if request is None or request.future is not state['future']:
            state['invalid'] = True
            self.poisoned_generation = state['generation']
            return
        state['ended'] = True
        self.original_end(req_id)

    def _request_timeout(self):
        timeout = self.client._settings.ib_request_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or timeout <= 0 or timeout > 300 or not math.isfinite(timeout)):
            raise TradingConnectionError('Invalid account observation timeout')
        return float(timeout)

    @asynccontextmanager
    async def _hold_lock(self):
        try:
            await asyncio.wait_for(self.lock.acquire(), timeout=self._request_timeout())
        except TimeoutError:
            raise TradingConnectionError('Account observation queue timed out') from None
        try:
            yield
        finally:
            self.lock.release()

    async def _bounded_call(self, operation, *, timeout_message, failure_message):
        try:
            return await asyncio.wait_for(operation(), timeout=self._request_timeout())
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            message = timeout_message
        except Exception:
            message = failure_message
        raise TradingConnectionError(message)

    async def observe(self, *, account: str, ledger_only: bool) -> AccountMultiObservation:
        if (not isinstance(account, str) or not account.startswith('DU') or account != account.strip()
                or type(ledger_only) is not bool
                or (self.client._settings.ib_paper_account and self.client._settings.ib_paper_account != account)):
            raise TradingValidationError('A selected Paper account and explicit account-update mode are required')
        async with self._hold_lock():
            await self._bounded_call(self.client.ensure_connected,
                timeout_message='Account observation connection timed out',
                failure_message='Account observation connection failed')
            generation = self.client._session_generation
            if not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
                raise TradingConnectionError('A valid Paper session generation is required')
            if self.poisoned_generation == generation:
                raise TradingConnectionError('Account observation requires a broker reconnect')
            if not self._hooks_intact():
                raise TradingConnectionError('Account observation callbacks changed')
            accounts = list(await self._bounded_call(self.client.managed_accounts,
                timeout_message='Account observation selection timed out',
                failure_message='Account observation selection failed'))
            if not self._hooks_intact():
                raise TradingConnectionError('Account observation callbacks changed')
            if (accounts != [account] or not self.client.is_connected() or self.client.connected_mode != 'paper'
                    or self.client._session_generation != generation):
                raise TradingValidationError('A sole stable Paper account is required')
            if len(self.owned) >= MAX_OWNED_REQUESTS:
                raise TradingConnectionError('Account observation ID limit reached; create a new client')
            req_id = self.ib.client.getReqId()
            request_key = ReqIdKey(req_id) if type(req_id) is int and 0 <= req_id < 2_147_483_647 else None
            if (request_key is None or req_id in self.owned
                    or self.ib.wrapper.requests.answering(request_key)):
                raise TradingConnectionError('Invalid, reused, or conflicting account observation request identity')
            state = {'account': account, 'generation': generation, 'rows': [], 'ended': False,
                     'invalid': False, 'ready_seen': False, 'future': None}
            self.owned[req_id] = state
            errors = []
            def on_error(callback_id, _code, _message, _contract):
                if callback_id == req_id and not errors:
                    errors.append(True)
            self.ib.errorEvent.connect(on_error)
            sent = False
            future = None
            try:
                future = self.ib.wrapper.requests.open(request_key, container=[]).future
                state['future'] = future
                sent = True
                self.ib.client.reqAccountUpdatesMulti(req_id, account, '', ledger_only)
                await asyncio.wait_for(future, timeout=self._request_timeout())
                if errors or state['invalid'] or not state['ended'] or not self._hooks_intact() or self.decoder_guard.failed:
                    raise TradingConnectionError('Account observation failed or was ambiguous')
                accounts_after = list(await self._bounded_call(self.client.managed_accounts,
                    timeout_message='Account observation revalidation timed out',
                    failure_message='Account observation revalidation failed'))
                if (not self.client.is_connected() or self.client.connected_mode != 'paper'
                        or self.client._session_generation != generation or accounts_after != accounts
                        or not self._hooks_intact() or errors or state['invalid']):
                    raise TradingConnectionError('Paper account or session changed during account observation')
                return AccountMultiObservation(account=account, rows=tuple(state['rows']),
                    session_generation=generation, observer_session_id=self.observer_session_id, request_id=req_id,
                    ledger_only=ledger_only, observed_at=datetime.now(UTC),
                    account_ready_key_seen=state['ready_seen'], end_marker_seen=state['ended'])
            except asyncio.CancelledError:
                raise
            except (TradingConnectionError, TradingValidationError):
                raise
            except Exception:
                if errors or state['invalid'] or self.decoder_guard.failed:
                    raise TradingConnectionError('Account observation failed or was ambiguous') from None
                raise TradingConnectionError('Account observation failed') from None
            finally:
                self.owned[req_id] = None
                # Only retire our own pending future; a late end callback is ignored.
                current = self.ib.wrapper.requests.get(request_key)
                if future is not None and current is not None and current.future is future:
                    self.ib.wrapper.requests.cancel(request_key, 'account observation request retired', sent=sent)
                try:
                    if (sent and self.client.is_connected() and self.client.ib is self.ib
                            and self.client._session_generation == generation):
                        self.ib.client.cancelAccountUpdatesMulti(req_id)
                except Exception:
                    self.poisoned_generation = generation
                    raise TradingConnectionError('Account observation cancellation failed; reconnect before retrying') from None
                finally:
                    self.ib.errorEvent.disconnect(on_error)
