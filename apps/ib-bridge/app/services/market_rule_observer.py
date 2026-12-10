"""Read-only market-rule observations with late-callback isolation.

IBKR identifies a callback by rule ID, not by a unique request. Each rule ID
is requested at most once for this client object; a successful result may be
reused in the same broker session and a failed attempt requires a new client.
These observations never authorize orders.
"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
import math

from ib_async import PriceIncrement

from app.core.errors import TradingConnectionError, TradingValidationError

MAX_RULES = 1024
MAX_BANDS = 512


@dataclass(frozen=True)
class MarketRuleObservation:
    increments: tuple[PriceIncrement, ...]
    observed_at: datetime
    from_cache: bool


class MarketRuleObserver:
    _MESSAGE_ID = 93  # marketRule

    def __init__(self, client):
        self.client = client
        self.ib = client.ib
        self.lock = asyncio.Lock()
        self.owned = {}
        self.cache = {}
        self.original = self.ib.wrapper.marketRule
        self.ib.wrapper.marketRule = self._on_rule
        self.decoder = self.ib.client.decoder
        self.original_decoder = self.decoder.handlers.get(self._MESSAGE_ID)
        if not callable(self.original_decoder):
            raise TradingConnectionError('Market rule decoder is unavailable')
        self.decoder.handlers[self._MESSAGE_ID] = self._decode_rule

    def _hooks_intact(self):
        return (self.client.ib is self.ib and self.ib.client.decoder is self.decoder
                and self.decoder.handlers.get(self._MESSAGE_ID) == self._decode_rule
                and self.ib.wrapper.marketRule == self._on_rule)

    def _decode_rule(self, fields):
        """Catch malformed market-rule frames before Decoder.interpret logs them."""
        try:
            rule_id = int(fields[2])
            band_count = int(fields[3])
        except (IndexError, TypeError, ValueError, OverflowError):
            for state in self.owned.values():
                if state is not None and not state['ended']:
                    state['invalid'] = True
            return None

        state = self.owned.get(rule_id)
        if rule_id in self.owned and (state is None or state['ended']):
            return None
        # Validate the frame shape before the SDK's decoder indexes band values.
        if band_count < 0 or band_count > MAX_BANDS or len(fields) != 4 + band_count * 2:
            if state is not None:
                state['invalid'] = True
            return None
        try:
            return self.original_decoder(fields)
        except Exception:
            # Decoder.interpret normally logs the entire frame and suppresses
            # parsing errors. Never let malformed callback data bless a partial result.
            if state is not None:
                state['invalid'] = True
            return None

    def _on_rule(self, rule_id, increments):
        if rule_id not in self.owned:
            self.original(rule_id, increments)
            return
        state = self.owned[rule_id]
        if state is None or state['ended']:
            return
        if (not self._hooks_intact() or not self.client.is_connected()
                or self.client._session_generation != state['generation']):
            state['invalid'] = True
            return
        key = f'marketRule-{rule_id}'
        if self.ib.wrapper._futures.get(key) is not state['future']:
            state['invalid'] = True
            if not state['future'].done():
                state['future'].set_exception(TradingConnectionError('Market rule request identity changed'))
            return
        try:
            if not isinstance(increments, (list, tuple)) or len(increments) > MAX_BANDS:
                raise ValueError('invalid bands')
            copied = []
            edges = set()
            for item in increments:
                edge, increment = item.lowEdge, item.increment
                if (not isinstance(edge, (int, float)) or isinstance(edge, bool)
                        or not isinstance(increment, (int, float)) or isinstance(increment, bool)
                        or not math.isfinite(edge) or not math.isfinite(increment)
                        or abs(edge) >= 1e100 or not 0 < increment < 1e100 or edge in edges):
                    raise ValueError('invalid bands')
                edges.add(edge)
                copied.append(PriceIncrement(edge, increment))
            state['rows'] = tuple(sorted(copied, key=lambda item: item.lowEdge))
        except (AttributeError, TypeError, ValueError, OverflowError):
            state['invalid'] = True
            state['rows'] = ()
        state['ended'] = True
        self.original(rule_id, list(state['rows']))

    @asynccontextmanager
    async def _hold_lock(self):
        timeout = self.client._settings.ib_request_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 300):
            raise TradingConnectionError('Invalid market rule timeout')
        try:
            await asyncio.wait_for(self.lock.acquire(), timeout=timeout)
        except TimeoutError:
            raise TradingConnectionError('Market rule queue timed out') from None
        try:
            yield
        finally:
            self.lock.release()

    async def observe(self, rule_id: int) -> MarketRuleObservation:
        if type(rule_id) is not int or not 0 < rule_id < 2147483647:
            raise TradingValidationError('Market rule ID must be a positive broker ID')
        async with self._hold_lock():
            try:
                await asyncio.wait_for(self.client.ensure_connected(), timeout=self.client._settings.ib_request_timeout_seconds)
            except TimeoutError:
                message = 'Market rule connection timed out'
            except Exception:
                message = 'Market rule connection failed'
            else:
                message = None
            if message is not None:
                raise TradingConnectionError(message)
            generation = self.client._session_generation
            if (not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0
                    or not self.client.is_connected() or not self._hooks_intact()):
                raise TradingConnectionError('Market rule session or callback identity is invalid')
            cached = self.cache.get(rule_id)
            if cached is not None and cached[0] == generation:
                return MarketRuleObservation(increments=cached[1], observed_at=cached[2], from_cache=True)
            if rule_id in self.owned:
                raise TradingConnectionError('Market rule ID cannot be safely requested again; create a new client')
            if len(self.owned) >= MAX_RULES:
                raise TradingConnectionError('Market rule observation limit reached; create a new client')
            key = f'marketRule-{rule_id}'
            if key in self.ib.wrapper._futures or key in self.ib.wrapper._results:
                raise TradingConnectionError('Market rule request identity is already in use')
            state = {'generation': generation, 'future': None, 'rows': (), 'ended': False, 'invalid': False}
            self.owned[rule_id] = state
            errors = []
            def on_error(req_id, _code, _message, _contract):
                if req_id == rule_id and not errors:
                    errors.append(True)
            self.ib.errorEvent.connect(on_error)
            future = None
            own_container = None
            try:
                future = self.ib.wrapper.startReq(key)
                own_container = self.ib.wrapper._results.get(key)
                state['future'] = future
                self.ib.client.reqMarketRule(rule_id)
                await asyncio.wait_for(future, timeout=self.client._settings.ib_request_timeout_seconds)
                if (errors or state['invalid'] or not state['ended'] or not self._hooks_intact()
                        or not self.client.is_connected() or self.client._session_generation != generation):
                    raise TradingConnectionError('Market rule observation failed or session changed')
                observed_at = datetime.now(UTC)
                self.cache[rule_id] = (generation, state['rows'], observed_at)
                return MarketRuleObservation(increments=state['rows'], observed_at=observed_at, from_cache=False)
            except asyncio.CancelledError:
                raise
            except (TradingConnectionError, TradingValidationError):
                raise
            except Exception:
                raise TradingConnectionError('Market rule observation failed; create a new client before retrying this rule') from None
            finally:
                self.owned[rule_id] = None
                wrapper = self.ib.wrapper
                if future is not None and wrapper._futures.get(key) is future:
                    wrapper._endReq(key)
                elif key not in wrapper._futures and wrapper._results.get(key) is own_container:
                    wrapper._results.pop(key, None)
                self.ib.errorEvent.disconnect(on_error)
