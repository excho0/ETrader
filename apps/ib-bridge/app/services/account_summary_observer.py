"""Legacy request-scoped IB account-summary callback observer.

ib_async's summary cache drops request IDs. This observer intercepts IDs it
owns, preserves valid foreign callbacks and discards late rows for owned IDs.
Malformed rows are rejected before Decoder.wrap can log their values. The hook
relies on the pinned ib_async callback interface. Production account-value
snapshots use isolated_account_values because the active Paper TWS does not
return accountSummary callbacks for this deployment.
"""
import asyncio
import logging
import math
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from ib_async._requests import ReqIdKey

from ib_async import AccountValue

from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard

MAX_ROWS = 2048
MAX_OWNED_REQUESTS = 4096
MAX_REQUEST_ID_PROBES = 64
TAGS = (
    'AccountType,NetLiquidation,TotalCashValue,SettledCash,AccruedCash,BuyingPower,'
    'EquityWithLoanValue,PreviousDayEquityWithLoanValue,GrossPositionValue,RegTEquity,'
    'RegTMargin,SMA,InitMarginReq,MaintMarginReq,AvailableFunds,ExcessLiquidity,Cushion,'
    'FullInitMarginReq,FullMaintMarginReq,FullAvailableFunds,FullExcessLiquidity,'
    'LookAheadNextChange,LookAheadInitMarginReq,LookAheadMaintMarginReq,'
    'LookAheadAvailableFunds,LookAheadExcessLiquidity,HighestSeverity,DayTradesRemaining,'
    'DayTradesRemainingT+1,DayTradesRemainingT+2,DayTradesRemainingT+3,'
    'DayTradesRemainingT+4,Leverage,$LEDGER:ALL'
)
_LOGGER = logging.getLogger('uvicorn.app.account_summary')


class AccountSummaryObserver:
    _MESSAGE_ID = 63  # accountSummary

    def __init__(self, client):
        self.client = client
        self.ib = client.ib
        self.lock = asyncio.Lock()
        self.owned = {}
        self.original = self.ib.wrapper.accountSummary
        self.original_end = self.ib.wrapper.accountSummaryEnd
        self.decoder = self.ib.client.decoder
        def valid_summary(proto):
            return (proto.HasField('reqId')
                    and all(proto.HasField(name) for name in ('account', 'tag', 'value', 'currency'))
                    and 0 <= proto.reqId < 2_147_483_647
                    and all(isinstance(value, str) and len(value) <= 512
                            for value in (proto.account, proto.tag, proto.value, proto.currency))
                    and bool(proto.account) and bool(proto.tag))
        self.decoder_guard = ProtobufDecoderGuard(
            self.decoder, (self._MESSAGE_ID,), validators={self._MESSAGE_ID: valid_summary},
            max_payload_bytes={self._MESSAGE_ID: 16_384},
        )
        self.ib.wrapper.accountSummary = self._on_summary
        self.ib.wrapper.accountSummaryEnd = self._on_end
        self.poisoned_generation = None

    def _hooks_intact(self):
        return (self.client.ib is self.ib
                and self.ib.client.decoder is self.decoder
                and self.decoder_guard.intact()
                and not self.decoder_guard.failed
                and self.ib.wrapper.accountSummary == self._on_summary
                and self.ib.wrapper.accountSummaryEnd == self._on_end)

    def _on_summary(self, req_id, account, tag, value, currency):
        # Keep owned IDs for this client lifetime so late callbacks cannot
        # contaminate a later session or finish a foreign request.
        if req_id not in self.owned:
            self.original(req_id, account, tag, value, currency)
            return
        state = self.owned[req_id]
        if state is None or state['ended']:
            return
        if state['generation'] != self.client._session_generation:
            state['invalid'] = True
            return
        if state is not None and not state['ended'] and state['generation'] == self.client._session_generation:
            if len(state['rows']) >= MAX_ROWS:
                state['overflow'] = True
            else:
                state['rows'].append(AccountValue(account, tag, value, currency, ''))

    def _on_end(self, req_id):
        if req_id not in self.owned:
            self.original_end(req_id)
            return
        state = self.owned[req_id]
        if state is None or state['ended'] or state['generation'] != self.client._session_generation:
            return
        request = self.ib.wrapper.requests.get(ReqIdKey(req_id))
        if request is None or request.future is not state['future']:
            state['invalid'] = True
            self.poisoned_generation = self.client._session_generation
            return
        state['ended'] = True
        self.original_end(req_id)

    def _request_timeout(self) -> float:
        timeout = self.client._settings.ib_request_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or timeout <= 0 or timeout > 300 or not math.isfinite(timeout)):
            raise TradingConnectionError('Invalid account summary request timeout')
        return float(timeout)

    @asynccontextmanager
    async def _hold_lock(self):
        timeout = self._request_timeout()
        try:
            await asyncio.wait_for(self.lock.acquire(), timeout=timeout)
        except TimeoutError:
            raise TradingConnectionError('Account summary observation queue timed out') from None
        try:
            yield
        finally:
            self.lock.release()

    async def _bounded_call(self, operation, *, timeout_message: str, failure_message: str):
        timeout = self._request_timeout()
        try:
            return await asyncio.wait_for(operation(), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            message = timeout_message
        except Exception:
            message = failure_message
        # Raise outside the handler so arbitrary broker exception text is not
        # retained as traceback context.
        raise TradingConnectionError(message)

    async def observe(self, account: str | None):
        async with self._hold_lock():
            await self._bounded_call(self.client.ensure_connected,
                timeout_message='Account summary connection timed out',
                failure_message='Account summary connection failed')
            generation = self.client._session_generation
            if self.poisoned_generation == generation:
                raise TradingConnectionError('Account summary observation requires a broker reconnect')
            if not self._hooks_intact():
                raise TradingConnectionError('Account summary callbacks changed')
            accounts = list(await self._bounded_call(self.client.managed_accounts,
                timeout_message='Account summary account selection timed out',
                failure_message='Account summary account selection failed'))
            if not self._hooks_intact():
                raise TradingConnectionError('Account summary callbacks changed')
            if (not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts)
                    or len(set(accounts)) != len(accounts)
                    or (account is not None and (not account or accounts != [account]))
                    or not self.client.is_connected() or self.client._session_generation != generation):
                raise TradingValidationError('Stable broker account identity is required')
            if len(self.owned) >= MAX_OWNED_REQUESTS:
                raise TradingConnectionError('Account summary observation limit reached; create a new client')
            # The SDK's next request ID can already be present in its wrapper
            # registries (for example, if another request path reserved it).
            # Skip a small bounded number of occupied IDs before sending
            # anything; never reuse an ID owned by this observer or another
            # outstanding SDK request.
            req_id = None
            for _ in range(MAX_REQUEST_ID_PROBES):
                candidate = self.ib.client.getReqId()
                # ib_async can return zero when the broker's nextValidId is zero.
                if (not isinstance(candidate, int) or isinstance(candidate, bool)
                        or candidate < 0 or candidate >= 2_147_483_647):
                    raise TradingConnectionError('Invalid broker request identity')
                request_key = ReqIdKey(candidate)
                if candidate not in self.owned and not self.ib.wrapper.requests.answering(request_key):
                    req_id = candidate
                    break
            if req_id is None:
                raise TradingConnectionError('No free broker request identity is available')
            state = {'rows': [], 'overflow': False, 'ended': False, 'invalid': False, 'future': None, 'generation': generation}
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
                self.ib.client.reqAccountSummary(req_id, 'All', TAGS)
                await asyncio.wait_for(future, timeout=self._request_timeout())
                if (errors or state['overflow'] or state['invalid'] or not state['ended'] or not self._hooks_intact()
                        or self.decoder_guard.failed):
                    raise TradingConnectionError('Broker account summary failed or exceeded the observation limit')
                accounts_after = list(await self._bounded_call(self.client.managed_accounts,
                    timeout_message='Account summary account revalidation timed out',
                    failure_message='Account summary account revalidation failed'))
                if (not self.client.is_connected() or self.client._session_generation != generation
                        or accounts_after != accounts or not self.client.is_connected()
                        or self.client._session_generation != generation or errors or state['overflow'] or state['invalid']
                        or not self._hooks_intact()):
                    raise TradingConnectionError('Broker session changed during account summary observation')
                rows = list(state['rows'])
                # IBKR emits $LEDGER:ALL aggregate rows with account="All".
                # They cannot be attributed to a managed account, so omit
                # them from this account-scoped observation. Any other
                # unrecognized account still invalidates the whole response.
                rows = [row for row in rows if row.account != 'All']
                if any(not isinstance(row.account, str) or row.account not in accounts for row in rows):
                    raise TradingConnectionError('Broker account summary contains an unknown account')
                return rows, datetime.now(UTC)
            except asyncio.CancelledError:
                raise
            except (TradingConnectionError, TradingValidationError):
                raise
            except Exception as exc:
                # Preserve a useful diagnostic while keeping broker-provided
                # exception text, account data, and callback payloads private.
                _LOGGER.warning(
                    'Broker account summary observation failed '
                    '(exception=%s, rows=%s, ended=%s, invalid=%s, broker_errors=%s)',
                    type(exc).__name__, len(state['rows']), state['ended'], state['invalid'], len(errors),
                )
                if isinstance(exc, TimeoutError):
                    raise TradingConnectionError('Broker account summary request timed out') from None
                if errors or state['overflow'] or state['invalid'] or self.decoder_guard.failed:
                    raise TradingConnectionError(
                        'Broker account summary failed or exceeded the observation limit'
                    ) from None
                raise TradingConnectionError('Broker account summary observation failed') from None
            finally:
                # Keep the ID reserved for this client, so a late callback can
                # never leak into ib_async's shared account-summary cache.
                self.owned[req_id] = None
                current = self.ib.wrapper.requests.get(request_key)
                if future is not None and current is not None and current.future is future:
                    self.ib.wrapper.requests.cancel(request_key, 'account summary request retired', sent=sent)
                try:
                    if (sent and self.client.is_connected() and self.client.ib is self.ib
                            and self.client._session_generation == generation):
                        self.ib.client.cancelAccountSummary(req_id)
                except Exception:
                    self.poisoned_generation = generation
                    raise TradingConnectionError('Account summary cancellation failed; reconnect before retrying') from None
                finally:
                    self.ib.errorEvent.disconnect(on_error)
