"""Request-scoped option-chain callbacks; observations never authorize orders."""
import asyncio
import math
from contextlib import asynccontextmanager

from ib_async import OptionChain
from ib_async._requests import ReqIdKey

from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard

MAX_REQUESTS = 4096
MAX_CHAINS = 256
MAX_VALUES = 10000


def _valid_option_chain_proto(proto) -> bool:
    if not proto.HasField('reqId') or not 0 < proto.reqId < 2_147_483_647:
        return False
    if (len(proto.expirations) > MAX_VALUES or len(proto.strikes) > MAX_VALUES
            or len(proto.expirations) + len(proto.strikes) > MAX_VALUES):
        return False
    if any(not isinstance(value, str) or len(value) > 128 for value in
           (proto.exchange, proto.tradingClass, proto.multiplier)):
        return False
    if any(not value or len(value) > 32 or not value.isascii() or not value.isdecimal()
           for value in proto.expirations):
        return False
    return all(math.isfinite(value) and abs(value) < 1e100 for value in proto.strikes)


class OptionChainObserver:
    _MESSAGE_ID = 75  # securityDefinitionOptionParameter

    def __init__(self, client):
        self.client = client
        self.ib = client.ib
        self.lock = asyncio.Lock()
        self.owned = {}
        self.original_row = self.ib.wrapper.securityDefinitionOptionParameter
        self.original_end = self.ib.wrapper.securityDefinitionOptionParameterEnd
        self.decoder = self.ib.client.decoder
        self.protobuf_guard = ProtobufDecoderGuard(
            self.decoder, (self._MESSAGE_ID,), validators={self._MESSAGE_ID: _valid_option_chain_proto},
            max_payload_bytes={self._MESSAGE_ID: 4_194_304},
        )
        self.ib.wrapper.securityDefinitionOptionParameter = self._row
        self.ib.wrapper.securityDefinitionOptionParameterEnd = self._end

    def _hooks_intact(self):
        return (self.client.ib is self.ib and self.ib.client.decoder is self.decoder
                and self.protobuf_guard.intact() and not self.protobuf_guard.failed
                and self.ib.wrapper.securityDefinitionOptionParameter == self._row
                and self.ib.wrapper.securityDefinitionOptionParameterEnd == self._end)

    def _row(self, req_id, exchange, underlying_id, trading_class, multiplier, expirations, strikes):
        if req_id not in self.owned:
            self.original_row(req_id, exchange, underlying_id, trading_class, multiplier, expirations, strikes)
            return
        state = self.owned[req_id]
        if state is None or state['ended']:
            return
        if (not self._hooks_intact() or not self.client.is_connected()
                or self.client._session_generation != state['generation']):
            state['invalid'] = True
            return
        raw_id = str(underlying_id) if type(underlying_id) in (int, str) else ''
        if (not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 10
                or int(raw_id) != state['underlying'] or len(state['rows']) >= MAX_CHAINS
                or any(not isinstance(x, str) or len(x) > 128 for x in (exchange, trading_class, multiplier))
                or not isinstance(expirations, (tuple, list, set)) or not isinstance(strikes, (tuple, list, set))
                or len(expirations) > MAX_VALUES or len(strikes) > MAX_VALUES
                or state['values'] + len(expirations) + len(strikes) > MAX_VALUES):
            state['invalid'] = True
            return
        try:
            invalid = (any(not isinstance(x, str) or len(x) > 32 or not x.isascii() or not x.isdecimal() for x in expirations)
                       or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)
                              or abs(x) >= 1e100 for x in strikes))
        except (OverflowError, TypeError, ValueError):
            invalid = True
        if invalid:
            state['invalid'] = True
            return
        state['values'] += len(expirations) + len(strikes)
        state['rows'].append(OptionChain(exchange, raw_id, trading_class, multiplier, list(expirations), list(strikes)))

    def _end(self, req_id):
        if req_id not in self.owned:
            self.original_end(req_id)
            return
        state = self.owned[req_id]
        if state is None or state['ended'] or self.client._session_generation != state['generation']:
            return
        request = self.ib.wrapper.requests.get(ReqIdKey(req_id))
        if request is None or request.future is not state['future']:
            state['invalid'] = True
            if state['future'] is not None and not state['future'].done():
                state['future'].set_exception(TradingConnectionError('Option chain request identity changed'))
            return
        state['ended'] = True
        self.original_end(req_id)

    def _timeout(self):
        timeout = self.client._settings.ib_request_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 300):
            raise TradingConnectionError('Invalid option chain timeout')
        return timeout

    @asynccontextmanager
    async def _hold_lock(self):
        try:
            await asyncio.wait_for(self.lock.acquire(), self._timeout())
        except TimeoutError:
            raise TradingConnectionError('Option chain queue timed out') from None
        try:
            yield
        finally:
            self.lock.release()

    async def observe(self, underlying, futures_exchange, generation):
        async with self._hold_lock():
            if (not self._hooks_intact() or not self.client.is_connected()
                    or self.client._session_generation != generation or type(generation) is not int or generation <= 0):
                raise TradingConnectionError('Option chain session or callbacks changed')
            if len(self.owned) >= MAX_REQUESTS:
                raise TradingConnectionError('Option chain observation limit reached; create a new client')
            req_id = self.ib.client.getReqId()
            request_key = ReqIdKey(req_id) if type(req_id) is int and req_id > 0 else None
            if (request_key is None or req_id >= 2_147_483_647 or req_id in self.owned
                    or self.ib.wrapper.requests.answering(request_key)):
                raise TradingConnectionError('Option chain request identity is invalid or reused')
            pending = self.ib.wrapper.requests.open(request_key, contract=underlying, container=[])
            state = {'underlying': underlying.conId, 'generation': generation, 'rows': [],
                     'ended': False, 'invalid': False, 'future': pending.future, 'values': 0}
            self.owned[req_id] = state
            errors = []
            def on_error(callback_id, _code, _message, _contract):
                if callback_id == req_id and not errors:
                    errors.append(True)
            self.ib.errorEvent.connect(on_error)
            future = pending.future
            sent = False
            failed = False
            try:
                sent = True
                self.ib.client.reqSecDefOptParams(req_id, underlying.symbol, futures_exchange,
                                                   underlying.secType, underlying.conId)
                await asyncio.wait_for(future, self._timeout())
                if (errors or state['invalid'] or not state['ended'] or not self._hooks_intact()
                        or not self.client.is_connected() or self.client._session_generation != generation):
                    raise TradingConnectionError('Option chain observation failed or session changed')
                return list(state['rows'])
            except asyncio.CancelledError:
                raise
            except (TradingConnectionError, TradingValidationError):
                raise
            except Exception:
                failed = True
            finally:
                self.owned[req_id] = None
                current = self.ib.wrapper.requests.get(request_key)
                if current is not None and current.future is future:
                    self.ib.wrapper.requests.cancel(request_key, 'option chain observation retired', sent=sent)
                self.ib.errorEvent.disconnect(on_error)
            if failed:
                raise TradingConnectionError('Option chain observation failed')
