import asyncio
import copy
import logging
import math
import threading
from datetime import UTC, datetime
from typing import Literal, TypedDict
from ib_async import AccountValue, ComboLeg, Contract, ContractDetails, DeltaNeutralContract, Fill, IB, Order, OrderState, PnL, PnLSingle, PortfolioItem, Position, StartupFetch, StartupFetchALL, Ticker, Trade, util

from app.core.config import Settings
from app.core.contract_types import DISCOVERY_ONLY_SEC_TYPES
from app.core.error_privacy import connection_failure_category
from app.core.errors import PreSendAccountObservationRejected, PreSendFxObservationRejected, PreSendQuoteRejected, TradingConnectionError, TradingValidationError
from app.core.instrument_types import InstrumentType
from app.models.trading import ComboHistoryRequest, ComboQuoteRequest, ContractDiscoveryRequest, GenericHistoryRequest, InstrumentContractSpec, OptionChainRequest, PaperMarginPreviewRequest
from app.services.products.quote_values import generic_quote_values
from app.services.products.registry import get_product_adapter
from app.services import execution_guard
from app.services.startup_sync_guard import guard_startup_sync
from app.services.bounded_execution_collector import BoundedExecutions, observe_isolated_executions


_MAX_CONTRACT_DETAILS_CALLBACKS = 512
_MAX_CONTRACT_DETAILS_FRAME_FIELDS = 512
_MAX_CONTRACT_DETAILS_FRAME_CHARS = 16_384
_MAX_SYMBOL_SAMPLE_DESCRIPTIONS = 4_096
_MAX_SYMBOL_SAMPLE_TYPES_PER_DESCRIPTION = 128
_MAX_SYMBOL_SAMPLE_TYPES_PER_FRAME = 16_384
_MAX_SYMBOL_SAMPLE_FRAME_FIELDS = 65_536
_MAX_SYMBOL_SAMPLE_FRAME_CHARS = 4_194_304
_MAX_DEPTH_VENUES = 4_096
_MAX_DEPTH_VENUE_FRAME_CHARS = 1_048_576
_MAX_NEWS_PROVIDER_ROWS = 512
_MAX_NEWS_PROVIDER_FRAME_CHARS = 262_144
_MAX_NEWS_ARTICLE_CHARS = 1_048_576
_CONTRACT_DETAILS_MESSAGE_IDS = (10, 18)  # contractDetails, bondContractDetails
_SYMBOL_SAMPLES_MESSAGE_ID = 79  # symbolSamples


class _NewsArticleDecoderGuard:
    """Bound article bodies before the pinned SDK materializes NewsArticle."""

    _MESSAGE_ID = 83

    def __init__(self, decoder) -> None:
        self.decoder = decoder
        self.original = decoder.handlers.get(self._MESSAGE_ID)
        if not callable(self.original):
            raise TradingConnectionError("News-article decoder is unavailable")
        self.abandoned_req_ids: set[int] = set()
        self.failed = False

    def decode(self, fields):
        try:
            if (not isinstance(fields, (list, tuple)) or len(fields) != 5
                    or any(type(value) is not str for value in fields)
                    or int(fields[0]) != 83):
                raise ValueError
            req_id, article_type = int(fields[2]), int(fields[3])
            if not 0 < req_id < 2_147_483_647 or article_type not in (0, 1):
                raise ValueError
            if req_id in self.abandoned_req_ids:
                self.abandoned_req_ids.discard(req_id)
                return None
            if (len(fields[4]) > _MAX_NEWS_ARTICLE_CHARS
                    or sum(map(len, fields)) > _MAX_NEWS_ARTICLE_CHARS + 256):
                raise ValueError
            return self.original(fields)
        except Exception:
            self.failed = True
            return None

    def intact(self) -> bool:
        return self.decoder.handlers.get(self._MESSAGE_ID) == self.decode


class _MarketDepthVenueDecoderGuard:
    """Bound the uncorrelated market-depth venue list before SDK allocation."""

    _MESSAGE_ID = 80

    def __init__(self, decoder) -> None:
        self.decoder = decoder
        self.original = decoder.handlers.get(self._MESSAGE_ID)
        if not callable(self.original):
            raise TradingConnectionError("Market-depth venue decoder is unavailable")
        self.failed = False
        self.in_request = False
        self.poisoned = False

    def decode(self, fields):
        # This response has no request ID. Once our request is retired after a
        # timeout, discard its late reply instead of completing a later future.
        if self.poisoned:
            return None
        if not self.in_request:
            return self.original(fields)
        try:
            if (not isinstance(fields, (list, tuple)) or len(fields) < 2
                    or len(fields) > 2 + _MAX_DEPTH_VENUES * 5
                    or any(type(value) is not str for value in fields)):
                raise ValueError
            if sum(map(len, fields)) > _MAX_DEPTH_VENUE_FRAME_CHARS:
                raise ValueError
            if int(fields[0]) != 80:
                raise ValueError
            count = int(fields[1])
            if not 0 <= count <= _MAX_DEPTH_VENUES or len(fields) != 2 + count * 5:
                raise ValueError
            if any(len(value) > 256 for value in fields[2:]):
                raise ValueError
            for index in range(6, len(fields), 5):
                int(fields[index])
            return self.original(fields)
        except Exception:
            # Decoder.interpret otherwise logs malformed raw frames and
            # suppresses parsing failures, potentially ending with partial rows.
            self.failed = True
            return None

    def intact(self) -> bool:
        return self.decoder.handlers.get(self._MESSAGE_ID) == self.decode


class _NewsProvidersDecoderGuard:
    """Bound the request-ID-less news-provider catalog before SDK allocation."""

    _MESSAGE_ID = 85

    def __init__(self, decoder) -> None:
        self.decoder = decoder
        self.original = decoder.handlers.get(self._MESSAGE_ID)
        if not callable(self.original):
            raise TradingConnectionError("News-provider decoder is unavailable")
        self.failed = False
        self.in_request = False
        self.poisoned = False

    def decode(self, fields):
        if self.poisoned:
            return None
        if not self.in_request:
            return self.original(fields)
        try:
            if (not isinstance(fields, (list, tuple)) or len(fields) < 2
                    or len(fields) > 2 + _MAX_NEWS_PROVIDER_ROWS * 2
                    or any(type(value) is not str for value in fields)):
                raise ValueError
            if sum(map(len, fields)) > _MAX_NEWS_PROVIDER_FRAME_CHARS or int(fields[0]) != 85:
                raise ValueError
            count = int(fields[1])
            if not 0 <= count <= _MAX_NEWS_PROVIDER_ROWS or len(fields) != 2 + count * 2:
                raise ValueError
            for index in range(2, len(fields), 2):
                if len(fields[index]) > 128 or len(fields[index + 1]) > 512:
                    raise ValueError
            return self.original(fields)
        except Exception:
            # Prevent Decoder.interpret from logging a raw malformed frame or
            # completing the shared catalog future with partial provider rows.
            self.failed = True
            return None

    def intact(self) -> bool:
        return self.decoder.handlers.get(self._MESSAGE_ID) == self.decode


def _contract_details_frame_is_bounded(fields: object) -> bool:
    """Reject oversized broker rows before they become cached Python objects."""
    if not isinstance(fields, (list, tuple)) or len(fields) > _MAX_CONTRACT_DETAILS_FRAME_FIELDS:
        return False
    chars = 0
    for value in fields:
        if type(value) is not str:
            return False
        chars += len(value)
        if chars > _MAX_CONTRACT_DETAILS_FRAME_CHARS:
            return False
    return True


def _symbol_samples_frame_is_bounded(fields: object, server_version: int) -> bool:
    """Bound message 79 before ib_async builds all ContractDescription rows."""
    if (not isinstance(fields, (list, tuple)) or len(fields) < 3
            or len(fields) > _MAX_SYMBOL_SAMPLE_FRAME_FIELDS):
        return False
    chars = 0
    for value in fields:
        if type(value) is not str:
            return False
        chars += len(value)
        if chars > _MAX_SYMBOL_SAMPLE_FRAME_CHARS:
            return False
    try:
        if int(fields[0]) != 79 or not 0 < int(fields[1]) < 2_147_483_647:
            return False
        count = int(fields[2])
        if not 0 <= count <= _MAX_SYMBOL_SAMPLE_DESCRIPTIONS:
            return False
        cursor = 3
        total_types = 0
        extra_fields = 2 if server_version >= 176 else 0
        for _ in range(count):
            if len(fields) - cursor < 6:
                return False
            con_id = int(fields[cursor])
            type_count = int(fields[cursor + 5])
            if (not 0 <= con_id < 2_147_483_647
                    or not 0 <= type_count <= _MAX_SYMBOL_SAMPLE_TYPES_PER_DESCRIPTION):
                return False
            total_types += type_count
            if total_types > _MAX_SYMBOL_SAMPLE_TYPES_PER_FRAME:
                return False
            cursor += 6 + type_count + extra_fields
            if cursor > len(fields):
                return False
        return cursor == len(fields)
    except (IndexError, TypeError, ValueError, OverflowError):
        return False


class QuoteResult(TypedDict):
    ticker: Ticker
    data_mode: str


class ConnectionTarget(TypedDict):
    backend: str
    mode: Literal["paper", "live"]
    host: str
    port: int


class HistoricalBarsBrokerError(ValueError):
    def __init__(self, code: int, *, ip_conflict: bool = False):
        self.code = code
        message = f"IBKR historical request failed (code {code})"
        if ip_conflict:
            message += "; broker reported a different-IP session conflict"
        super().__init__(message)


class IBGatewayClient:
    # 10167 announces a delayed-data fallback; ticks can still arrive afterward.
    _NONFATAL_MARKET_DATA_ERROR_CODES = frozenset({200, 300, 354, 10089})
    _INVALIDATING_HISTORICAL_ERROR_CODES = frozenset({162, 200})
    _HISTORICAL_IP_CONFLICT_FRAGMENT = "Trading TWS session is connected from a different IP address"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._ib = IB()
        self._lock = asyncio.Lock()
        self._logger = logging.getLogger("uvicorn.app.ib")
        self._connected_mode: Literal["paper", "live"] | None = None
        self._connected_host: str | None = None
        self._connected_port: int | None = None
        self._last_connection_failure_stage: str | None = None
        self._last_connection_failure_category: str | None = None
        self._connect_task: asyncio.Task[None] | None = None
        self._session_generation = 0
        self._risk_position_cache_guard = None
        self._risk_execution_cache_guard = None
        self._risk_open_order_cache_guard = None
        self._risk_pnl_cache_guard = None
        self._risk_market_data_decoder_guard = None
        self._observation_poisoned_generation: int | None = None
        self._observation_lock = asyncio.Lock()
        self._news_providers_lock = asyncio.Lock()
        self._news_providers_poisoned_generation: int | None = None
        self._news_providers_broker = None
        self._news_providers_decoder = None
        self._news_providers_decoder_guard: _NewsProvidersDecoderGuard | None = None
        self._depth_venues_lock = asyncio.Lock()
        self._depth_venues_poisoned_generation: int | None = None
        self._depth_venues_decoder = None
        self._depth_venues_decoder_guard: _MarketDepthVenueDecoderGuard | None = None
        self._market_data_lock = asyncio.Lock()
        self._symbol_search_lock = asyncio.Lock()
        self._symbol_search_broker = None
        self._symbol_search_wrapper = None
        self._symbol_search_original = None
        self._symbol_search_decoder = None
        self._symbol_search_original_decoder = None
        self._last_symbol_search_at: float | None = None
        self._symbol_search_generation: int | None = None
        self._symbol_search_pending: dict[int, tuple[object, object]] = {}
        self._symbol_search_used_ids: set[int] = set()
        self._symbol_search_decode_errors: set[int] = set()
        self._paper_whatif_lock = asyncio.Lock()
        self._paper_whatif_poisoned_generation: int | None = None
        self._paper_whatif_last_request: float | None = None
        self._contract_details_lock = asyncio.Lock()
        self._contract_details_pending_generations: set[int] = set()
        self._execution_snapshot_lock = asyncio.Lock()
        self._execution_snapshot_last_request: float | None = None
        self._historical_news_lock = asyncio.Lock()
        self._historical_news_poisoned_generation: int | None = None
        self._news_article_lock = asyncio.Lock()
        self._news_article_poisoned_generation: int | None = None
        self._news_article_decoder = None
        self._news_article_decoder_guard: _NewsArticleDecoderGuard | None = None
        self._news_article_guard_generation: int | None = None
        self._pnl_lock = asyncio.Lock()
        self._generic_pnl_poisoned_generation: int | None = None
        self._depth_venues_broker = None
        self._account_multi_observer = None
        self._market_rule_observer = None
        self._option_chain_observer = None
        self._disconnect_complete = asyncio.Event()
        self._disconnect_complete.set()

    @property
    def ib(self) -> IB:
        return self._ib

    @property
    def logger(self) -> logging.Logger:
        return self._logger

    def is_connected(self) -> bool:
        task = self._connect_task
        return (self._disconnect_complete.is_set() and self._ib.isConnected()
                and (task is None or (task.done() and self._connected_mode is not None)))

    @property
    def connected_mode(self) -> Literal["paper", "live"] | None:
        return self._connected_mode

    @property
    def connected_host(self) -> str | None:
        return self._connected_host

    @property
    def connected_port(self) -> int | None:
        return self._connected_port

    @property
    def last_connection_failure_stage(self) -> str | None:
        return self._last_connection_failure_stage

    @property
    def last_connection_failure_category(self) -> str | None:
        return self._last_connection_failure_category

    def _iter_backend_targets(self, mode: Literal["paper", "live"]) -> list[ConnectionTarget]:
        targets: list[ConnectionTarget] = []

        def add_target(backend: str, host: str, port: int) -> None:
            target: ConnectionTarget = {
                "backend": backend,
                "mode": mode,
                "host": host,
                "port": port,
            }
            if target not in targets:
                targets.append(target)

        backends = (("gateway", "tws") if self._settings.ib_broker_backend == "auto"
                    else (self._settings.ib_broker_backend,))
        for backend in backends:
            if backend == "gateway":
                host = self._settings.ib_gateway_host
                port = self._settings.ib_gateway_paper_port if mode == "paper" else self._settings.ib_gateway_live_port
            else:
                host = self._settings.ib_tws_host
                port = self._settings.ib_tws_paper_port if mode == "paper" else self._settings.ib_tws_live_port
            add_target(backend, host, port)
        return targets

    def connection_candidates(self) -> list[ConnectionTarget]:
        if self._settings.ib_target_mode == "paper":
            modes: list[Literal["paper", "live"]] = ["paper"]
        elif self._settings.ib_target_mode == "live":
            modes = ["live"]
        else:
            # In auto mode, once we have established a session against a specific
            # side, reconnect should prefer that same side rather than probing the
            # opposite mode on every disconnect. This keeps reconnect behavior
            # aligned with the active deployment and avoids noisy dual-port errors
            # after a paper-only gateway goes down.
            if self._connected_mode in {"paper", "live"}:
                modes = [self._connected_mode]
            else:
                fallback_mode: Literal["paper", "live"] = (
                    "live" if self._settings.ib_preferred_mode == "paper" else "paper"
                )
                modes = [self._settings.ib_preferred_mode, fallback_mode]

        return [candidate for mode in modes for candidate in self._iter_backend_targets(mode)]

    async def probe_socket(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
    ) -> None:
        reader = None
        writer = None
        if host is None or port is None:
            raise ValueError("probe_socket requires explicit host and port")
        target_host = host
        target_port = port
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(target_host, target_port),
                timeout=self._settings.ib_connect_timeout_seconds,
            )
        finally:
            if writer is not None:
                writer.close()
                await writer.wait_closed()

    async def _connect_once(self) -> None:
        errors: list[str] = []
        candidates = self.connection_candidates()
        primary_mode = candidates[0]["mode"] if candidates else None
        for candidate in candidates:
            broker = self._ib
            stage = "tcp_probe"
            try:
                await self.probe_socket(
                    host=candidate["host"],
                    port=candidate["port"],
                )
                stage = "local_client_prepare"
                self._logger.info(
                    "Connecting to IB target backend=%s mode=%s host=%s port=%s client_id=%s",
                    candidate["backend"],
                    candidate["mode"],
                    candidate["host"],
                    candidate["port"],
                    self._settings.ib_client_id,
                )
                if self._ib is not broker:
                    raise ConnectionError('Broker object changed during startup')
                if self._risk_position_cache_guard is not None:
                    self._risk_position_cache_guard.restore()
                    self._risk_position_cache_guard = None
                if self._risk_execution_cache_guard is not None:
                    self._risk_execution_cache_guard.restore()
                    self._risk_execution_cache_guard = None
                if self._risk_pnl_cache_guard is not None:
                    self._risk_pnl_cache_guard.restore()
                    self._risk_pnl_cache_guard = None
                if self._risk_open_order_cache_guard is not None:
                    self._risk_open_order_cache_guard.restore()
                    self._risk_open_order_cache_guard = None
                if self._risk_market_data_decoder_guard is not None:
                    self._risk_market_data_decoder_guard.restore()
                    self._risk_market_data_decoder_guard = None
                stage = "broker_api_connect_or_startup_sync"
                with guard_startup_sync(broker, is_current=lambda: self._ib is broker):
                    await broker.connectAsync(
                        candidate["host"],
                        candidate["port"],
                        clientId=self._settings.ib_client_id,
                        timeout=self._settings.ib_connect_timeout_seconds,
                        readonly=self._settings.ib_read_only,
                        raiseSyncErrors=True,
                        # The default startup fetch requests unbounded execution
                        # history into shared caches; historical reads use the
                        # separate bounded observer instead.
                        fetchFields=StartupFetchALL & ~StartupFetch.EXECUTIONS,
                    )
                    if self._ib is not broker:
                        raise ConnectionError('Broker object changed during startup')
                next_generation = self._session_generation + 1
                if type(next_generation) is not int or next_generation <= 0:
                    raise ConnectionError('Broker session generation is invalid')
                from app.services.risk_position_cache_guard import RiskPositionCacheDecoderGuard
                self._risk_position_cache_guard = RiskPositionCacheDecoderGuard(
                    self, broker, next_generation
                )
                from app.services.risk_execution_cache_guard import RiskExecutionCacheDecoderGuard
                self._risk_execution_cache_guard = RiskExecutionCacheDecoderGuard(
                    self, broker, next_generation
                )
                from app.services.risk_open_order_cache_guard import RiskOpenOrderCacheDecoderGuard
                self._risk_open_order_cache_guard = RiskOpenOrderCacheDecoderGuard(
                    self, broker, next_generation
                )
                from app.services.risk_pnl_cache_guard import RiskPnLCacheDecoderGuard
                self._risk_pnl_cache_guard = RiskPnLCacheDecoderGuard(self, broker, next_generation)
                from app.services.risk_market_data_decoder_guard import RiskMarketDataDecoderGuard
                self._risk_market_data_decoder_guard = RiskMarketDataDecoderGuard(
                    self, broker, next_generation
                )
                self._connected_host = candidate["host"]
                self._connected_mode = candidate["mode"]
                self._connected_port = candidate["port"]
                self._last_connection_failure_stage = None
                self._last_connection_failure_category = None
                self._session_generation += 1
                self._logger.info(
                    "Connected to IB target backend=%s mode=%s host=%s port=%s",
                    candidate["backend"],
                    self._connected_mode,
                    candidate["host"],
                    self._connected_port,
                )
                return
            except Exception as exc:
                self._connected_host = None
                self._connected_mode = None
                self._connected_port = None
                self._last_connection_failure_stage = stage
                self._last_connection_failure_category = connection_failure_category(exc)
                detail = (
                    f"{candidate['backend']}:{candidate['mode']}"
                    f"@{candidate['host']}:{candidate['port']} -> {connection_failure_category(exc)}"
                )
                errors.append(detail)
                try:
                    broker.disconnect()
                except Exception:
                    pass
                # In auto mode, a timeout on the primary candidate usually
                # means the selected gateway side is still booting and not
                # API-ready yet. Falling through to the opposite side just
                # adds noise and delays the next retry.
                if (
                    self._settings.ib_target_mode == "auto"
                    and primary_mode is not None
                    and candidate["mode"] == primary_mode
                    and isinstance(exc, TimeoutError)
                ):
                    break

        raise ConnectionError(" ; ".join(errors))

    async def connect(self) -> None:
        while True:
            await self._disconnect_complete.wait()
            async with self._lock:
                if not self._disconnect_complete.is_set():
                    continue
                connect_task = self._connect_task
                if connect_task is None:
                    if self._ib.isConnected():
                        return
                    connect_task = asyncio.create_task(self._connect_once())
                    self._connect_task = connect_task
                break

        try:
            await asyncio.shield(connect_task)
        finally:
            async with self._lock:
                if self._connect_task is connect_task and connect_task.done():
                    self._connect_task = None

    async def disconnect(self) -> None:
        while True:
            await self._disconnect_complete.wait()
            async with self._lock:
                if not self._disconnect_complete.is_set():
                    continue
                self._disconnect_complete.clear()
                connect_task = self._connect_task
                break
        try:
            if connect_task is not None and not connect_task.done():
                connect_task.cancel()
                try:
                    await connect_task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass
        finally:
            async with self._lock:
                try:
                    if self._ib.isConnected():
                        self._ib.disconnect()
                finally:
                    if self._connect_task is connect_task:
                        self._connect_task = None
                    self._connected_host = None
                    self._connected_mode = None
                    self._connected_port = None
                    self._disconnect_complete.set()

    async def ensure_connected(self) -> None:
        if self._connect_task is not None or not self._ib.isConnected():
            await self.connect()

    async def managed_accounts(self) -> list[str]:
        await self.ensure_connected()
        return list(self._ib.managedAccounts())

    def _paper_order_binding(self) -> tuple[int, str]:
        account = self._settings.ib_paper_account
        if (self._settings.ib_target_mode != "paper" or self._connected_mode != "paper"
                or not self._ib.isConnected() or not account or self._settings.ib_read_only
                or not self._settings.allow_paper_orders):
            raise TradingValidationError("Paper order requires enabled submission, a writable paper target and explicit IB_PAPER_ACCOUNT")
        if list(self._ib.managedAccounts()) != [account]:
            raise TradingValidationError("Paper account does not match the sole account in the broker session")
        if self._risk_execution_cache_guard is not None:
            self._risk_execution_cache_guard.require_healthy(self._session_generation)
        return self._session_generation, account

    async def capture_paper_order_binding(self) -> tuple[int, str]:
        await self.ensure_connected()
        return self._paper_order_binding()

    async def _require_paper_order_binding(self, expected: tuple[int, str]) -> None:
        await self.ensure_connected()
        if self._paper_order_binding() != expected:
            raise TradingValidationError("Broker session changed since the risk evaluation")

    def _place_bound_paper_order(self, contract: Contract, order: Order, binding: tuple[int, str],
                                 order_reference: str | None = None, *,
                                 market_quote_times: tuple[datetime | None, datetime | None] | None = None,
                                 account_observed_at: datetime | None = None,
                                 fx_quote_times: tuple[tuple[int, datetime | None, datetime | None], ...] | None = None,
                                 require_account_observation: bool = False) -> Trade:
        if getattr(order, "ocaGroup", ""):
            from app.services.oca_safety import require_verified_oca_controls
            require_verified_oca_controls(getattr(order, "orderRef", None), binding)
        broker = self._ib
        if self._paper_order_binding() != binding or self._ib is not broker:
            raise TradingValidationError("Broker session changed during order preparation")
        if order.account and order.account != binding[1]:
            raise TradingValidationError("Order account does not match the verified broker session")
        if require_account_observation:
            from app.services.risk.account_observation_deadline import require_recent_account_observation
            require_recent_account_observation(account_observed_at, self._settings.risk_account_observation_max_age_seconds)
        def require_recent_quote():
            if order.orderType != "MKT":
                return
            if market_quote_times is None or len(market_quote_times) != 2:
                raise PreSendQuoteRejected("Market order is missing quote receipt times at submission")
            now = datetime.now(UTC)
            for stamp in market_quote_times:
                if stamp is None or stamp.tzinfo is None or stamp.utcoffset() is None:
                    raise PreSendQuoteRejected("Market order has invalid quote receipt time at submission")
                age = (now - stamp.astimezone(UTC)).total_seconds()
                if age < 0 or age > self._settings.risk_quote_max_age_seconds:
                    raise PreSendQuoteRejected("Market order quote expired before submission")
        def require_recent_fx_quotes():
            if fx_quote_times is None:
                return
            now = datetime.now(UTC)
            for generation, *stamps in fx_quote_times:
                if generation != binding[0] or len(stamps) != 2:
                    raise PreSendFxObservationRejected("Pending-order FX evidence belongs to another broker session")
                for stamp in stamps:
                    if stamp is None or stamp.tzinfo is None or stamp.utcoffset() is None:
                        raise PreSendFxObservationRejected("Pending-order FX evidence has an invalid receipt time")
                    age = (now - stamp.astimezone(UTC)).total_seconds()
                    if age < 0 or age > self._settings.risk_quote_max_age_seconds:
                        raise PreSendFxObservationRejected("Pending-order FX quote expired before submission")
        require_recent_quote()
        require_recent_fx_quotes()
        order.account = binding[1]
        if order_reference is not None:
            order.orderRef = order_reference
        execution_guard.assert_owned()
        if getattr(order, "ocaGroup", ""):
            from app.services.oca_leg_journal import mark_attempted_reference
            mark_attempted_reference(order.orderRef, account=binding[1])
        execution_guard.mark_effect_possible()
        # Persisting the guard can block on SQLite. Recheck after it, before entering placeOrder.
        if require_account_observation:
            require_recent_account_observation(account_observed_at, self._settings.risk_account_observation_max_age_seconds)
        require_recent_quote()
        require_recent_fx_quotes()
        if self._ib is not broker or self._paper_order_binding() != binding or self._ib is not broker:
            raise TradingValidationError("Broker session changed during order preparation")
        try:
            return broker.placeOrder(contract, order)
        except (PreSendQuoteRejected, PreSendAccountObservationRejected, PreSendFxObservationRejected) as exc:
            # Once placeOrder is entered, even an unexpectedly typed exception
            # cannot prove that the broker did not receive the order.
            raise TradingValidationError("Broker submission outcome is uncertain") from exc

    @staticmethod
    def _assert_expected_contract(contract: Contract, expected_con_id: int, expected_sec_type: str) -> None:
        con_id = getattr(contract, "conId", None)
        if (type(expected_con_id) is not int or not 0 < expected_con_id < 2147483647
                or type(con_id) is not int or not 0 < con_id < 2147483647
                or con_id != expected_con_id or getattr(contract, "secType", None) != expected_sec_type
                or expected_sec_type not in {"STK", "CASH"}):
            raise TradingValidationError("Qualified order contract differs from the risk-checked contract")

    async def account_summary(self) -> list[AccountValue]:
        await self.ensure_connected()
        rows, _observed_at = await self.observe_account_summary(account=None)
        return rows

    async def observe_account_multi(self, *, account: str, ledger_only: bool):
        """Return Paper callbacks; no authorization or proof of freshness or completeness."""
        if self._account_multi_observer is None:
            from app.services.account_multi_observer import AccountMultiObserver
            self._account_multi_observer = AccountMultiObserver(self)
        return await self._account_multi_observer.observe(account=account, ledger_only=ledger_only)

    async def observe_account_summary(self, *, account: str | None) -> tuple[list[AccountValue], datetime]:
        """Read a bounded, account-scoped snapshot on the reserved observer client."""
        from app.services.isolated_account_values import observe_isolated_account_values

        async with self._execution_snapshot_lock:
            await self.ensure_connected()
            broker = self._ib
            generation = self._session_generation
            host, port, mode = self._connected_host, self._connected_port, self._connected_mode
            observer_id = self._settings.ib_execution_observer_client_id
            if observer_id is None or observer_id == self._settings.ib_client_id:
                raise TradingValidationError("A distinct reserved broker observer client ID is required")
            if not self.is_connected() or not host or port is None or mode not in ("paper", "live"):
                raise TradingConnectionError("Broker target is unavailable for account value observation")
            accounts = list(await self.managed_accounts())
            if (not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts)
                    or len(set(accounts)) != len(accounts)):
                raise TradingValidationError("Stable broker account identity is required")
            selected = accounts if account is None else [account] if account in accounts else []
            if not selected or len(selected) > 8:
                raise TradingValidationError("A supported managed account is required for account value observation")

            rows = []
            observed_at = None
            for selected_account in selected:
                result, received = await observe_isolated_account_values(
                    host=host, port=port, client_id=observer_id, account=selected_account,
                    timeout=self._settings.ib_request_timeout_seconds,
                )
                if (not self.is_connected() or self._session_generation != generation or self._ib is not broker
                        or (self._connected_host, self._connected_port, self._connected_mode) != (host, port, mode)):
                    raise TradingConnectionError("Broker session changed during account value observation")
                rows.extend(result)
                observed_at = received if observed_at is None else max(observed_at, received)
            if observed_at is None:
                raise TradingConnectionError("Broker account value observation returned no snapshot")
            return rows, observed_at

    async def positions(self) -> list[Position]:
        await self.ensure_connected()
        if self._risk_position_cache_guard is not None:
            self._risk_position_cache_guard.require_healthy(self._session_generation)
        return list(self._ib.positions())

    async def portfolio(self) -> list[PortfolioItem]:
        await self.ensure_connected()
        if self._risk_position_cache_guard is not None:
            self._risk_position_cache_guard.require_healthy(self._session_generation)
        return list(self._ib.portfolio())

    async def open_trades(self) -> list[Trade]:
        await self.ensure_connected()
        if self._risk_open_order_cache_guard is not None:
            self._risk_open_order_cache_guard.require_healthy(self._session_generation)
        return list(self._ib.openTrades())

    async def risk_open_trades(self) -> list[Trade]:
        """Combine a bounded broker snapshot with cached locally visible orders.

        The snapshot is not a subscription and cannot prove complete visibility.
        """
        class SessionChanged(Exception):
            pass

        async with self._observation_lock:
            await self.ensure_connected()
            generation = self._session_generation
            broker = self._ib
            if type(generation) is not int or generation <= 0 or not self.is_connected():
                raise TradingValidationError("A connected broker session is required for order snapshot")
            if self._observation_poisoned_generation == generation:
                raise TradingValidationError("Broker order snapshot is unavailable until reconnect")
            if self._risk_open_order_cache_guard is not None:
                self._risk_open_order_cache_guard.require_healthy(generation)
            decoder = broker.client.decoder
            handlers = decoder.handlers
            open_order_handler = handlers.get(5)  # openOrder
            if not callable(open_order_handler):
                self._observation_poisoned_generation = generation
                raise TradingValidationError("Broker order snapshot decoder is unavailable")
            decoder_errors: list[bool] = []

            def guarded_open_order(fields):
                try:
                    return open_order_handler(fields)
                except Exception:
                    # Decoder.interpret logs and suppresses callback errors by
                    # default. Do not expose the order frame or accept a partial
                    # risk snapshot when one open-order row could not be parsed.
                    decoder_errors.append(True)
                    return None

            try:
                before = list(broker.openTrades())
                if self._ib is not broker or self._session_generation != generation or not self.is_connected():
                    raise SessionChanged()
                if self._risk_open_order_cache_guard is None:
                    handlers[5] = guarded_open_order
                try:
                    snapshot = await asyncio.wait_for(broker.reqAllOpenOrdersAsync(),
                                                      timeout=self._settings.ib_request_timeout_seconds)
                finally:
                    if (self._risk_open_order_cache_guard is None
                            and handlers.get(5) is guarded_open_order):
                        handlers[5] = open_order_handler
                if self._risk_open_order_cache_guard is not None:
                    self._risk_open_order_cache_guard.require_healthy(generation)
                elif decoder_errors or handlers.get(5) is not open_order_handler:
                    raise ValueError("Broker returned malformed open-order data")
                if not isinstance(snapshot, (list, tuple)):
                    raise ValueError("Broker returned no snapshot")
                if self._ib is not broker or self._session_generation != generation or not self.is_connected():
                    raise SessionChanged()
                after = list(broker.openTrades())
                if self._ib is not broker or self._session_generation != generation or not self.is_connected():
                    raise SessionChanged()
            except asyncio.CancelledError:
                self._observation_poisoned_generation = generation
                raise
            except SessionChanged:
                self._observation_poisoned_generation = generation
                raise TradingValidationError("Broker session changed during order snapshot") from None
            except Exception:
                self._observation_poisoned_generation = generation
                raise TradingValidationError("Broker order snapshot failed; reconnect before retrying") from None
            # ib_async commonly returns the same Trade object through both
            # paths. Distinct objects are retained, even if duplicated, to
            # avoid accidentally dropping a real order under ambiguous IDs.
            combined = []
            seen = set()
            for trade in [*before, *snapshot, *after]:
                if id(trade) not in seen:
                    combined.append(trade)
                    seen.add(id(trade))
            return combined

    async def open_orders(self) -> list[Order]:
        await self.ensure_connected()
        if self._risk_open_order_cache_guard is not None:
            self._risk_open_order_cache_guard.require_healthy(self._session_generation)
        return list(self._ib.openOrders())

    async def fills(self) -> list[Fill]:
        await self.ensure_connected()
        if self._risk_execution_cache_guard is not None:
            self._risk_execution_cache_guard.require_healthy(self._session_generation)
        return list(self._ib.fills())

    @property
    def execution_price_revision_supported(self) -> bool:
        try:
            version = self._ib.client.serverVersion()
            return self.is_connected() and isinstance(version, int) and not isinstance(version, bool) and version >= 178
        except Exception:
            return False

    async def request_execution_snapshot(self, *, account: str) -> tuple[BoundedExecutions, bool]:
        """Read bounded observations on a reserved connection to the same target."""
        async with self._execution_snapshot_lock:
            await self.ensure_connected()
            broker = self._ib
            generation = self._session_generation
            if self._risk_execution_cache_guard is not None:
                self._risk_execution_cache_guard.require_healthy(generation)
            host, port, mode = self._connected_host, self._connected_port, self._connected_mode
            observer_id = self._settings.ib_execution_observer_client_id
            if observer_id is None or observer_id == self._settings.ib_client_id:
                raise TradingValidationError("A distinct reserved execution observer client ID is required")
            if not self.is_connected() or not host or port is None or mode not in ("paper", "live"):
                raise TradingConnectionError("Broker target is unavailable for execution observation")
            now = asyncio.get_running_loop().time()
            if self._execution_snapshot_last_request is not None and now - self._execution_snapshot_last_request < 15:
                raise TradingValidationError("Execution snapshots are rate limited; retry later")
            self._execution_snapshot_last_request = now
            result, revision_supported = await observe_isolated_executions(
                host=host, port=port, client_id=observer_id, account=account,
                timeout=self._settings.ib_request_timeout_seconds)
            if (not self.is_connected() or self._session_generation != generation or self._ib is not broker
                    or (self._connected_host, self._connected_port, self._connected_mode) != (host, port, mode)):
                raise TradingConnectionError("Broker session changed during execution snapshot")
            if self._risk_execution_cache_guard is not None:
                self._risk_execution_cache_guard.require_healthy(generation)
            return result, revision_supported

    async def _observe_fresh_pnl(self, *, account: str, model_code: str, con_id: int | None):
        """Wait for a new callback and retire only a subscription created here."""
        async with self._pnl_lock:
            await self.ensure_connected()
            generation = self._session_generation
            if self._risk_pnl_cache_guard is not None:
                self._risk_pnl_cache_guard.require_healthy(generation)
            if self._generic_pnl_poisoned_generation == generation:
                raise TradingValidationError("P&L observation requires reconnect")
            key = (account, model_code) if con_id is None else (account, model_code, con_id)
            candidates = self._ib.pnl(account) if con_id is None else self._ib.pnlSingle(account, conId=con_id)
            existing = [p for p in candidates if p.account == account and p.modelCode == model_code
                        and (con_id is None or p.conId == con_id)]
            event = self._ib.pnlEvent if con_id is None else self._ib.pnlSingleEvent
            if len(existing) > 1:
                raise TradingValidationError("Ambiguous P&L subscription")
            changed = asyncio.Event()
            target = None
            observed = None
            received = None
            created = False
            def on_update(value):
                nonlocal observed, received
                if value is target:
                    observed = copy.copy(value)
                    received = datetime.now(UTC)
                    changed.set()
            event.connect(on_update)
            try:
                if existing:
                    target = existing[0]
                else:
                    if len(self._ib.pnl()) + len(self._ib.pnlSingle()) >= self._settings.pnl_max_active_subscriptions:
                        raise TradingValidationError("P&L subscription limit reached")
                    created = True
                    request_failed = False
                    try:
                        target = (self._ib.reqPnL(account, model_code) if con_id is None
                                  else self._ib.reqPnLSingle(account, model_code, con_id))
                    except Exception:
                        request_failed = True
                    if request_failed:
                        raise TradingValidationError("P&L subscription request failed")
                try:
                    await asyncio.wait_for(changed.wait(), timeout=self._settings.ib_market_data_timeout_seconds)
                except TimeoutError:
                    pass
                if not self.is_connected() or self._session_generation != generation:
                    raise TradingValidationError("Broker session changed during P&L observation")
                return observed, received
            finally:
                event.disconnect(on_update)
                if created and self.is_connected() and self._session_generation == generation:
                    try:
                        wrapper = self._ib.wrapper
                        key_map = wrapper.pnlKey2ReqId if con_id is None else wrapper.pnlSingleKey2ReqId
                        object_map = wrapper.reqId2PnL if con_id is None else wrapper.reqId2PnlSingle
                        req_id = key_map.get(key)
                        if req_id is not None:
                            if target is not None and object_map.get(req_id) is not target:
                                raise RuntimeError("Subscription identity changed")
                            if con_id is None:
                                self._ib.cancelPnL(account, model_code)
                            else:
                                self._ib.cancelPnLSingle(account, model_code, con_id)
                    except Exception:
                        self._generic_pnl_poisoned_generation = generation
                    if self._generic_pnl_poisoned_generation == generation:
                        raise TradingValidationError("P&L subscription cleanup failed; reconnect before retrying")

    async def account_pnl(self, *, account: str, model_code: str = ""):
        return await self._observe_fresh_pnl(account=account, model_code=model_code, con_id=None)

    async def symbol_pnl_single(self, *, account: str, model_code: str, con_id: int):
        return await self._observe_fresh_pnl(account=account, model_code=model_code, con_id=con_id)

    async def observe_generic_pnl_single(self, *, account: str, model_code: str, con_id: int):
        return await self._observe_fresh_pnl(account=account, model_code=model_code, con_id=con_id)

    def _matching_pnl(self, *, account: str, model_code: str, con_id: int | None):
        candidates = self._ib.pnl(account) if con_id is None else self._ib.pnlSingle(account, conId=con_id)
        return [item for item in candidates if item.account == account and item.modelCode == model_code
                and (con_id is None or item.conId == con_id)]

    async def pnl_subscriptions(self) -> tuple[list[PnL], list[PnLSingle]]:
        async with self._pnl_lock:
            await self.ensure_connected()
            if self._risk_pnl_cache_guard is not None:
                self._risk_pnl_cache_guard.require_healthy(self._session_generation)
            return list(self._ib.pnl()), list(self._ib.pnlSingle())

    async def cancel_pnl_subscription(self, *, account: str, model_code: str,
                                      con_id: int | None, expected_generation: int, expected_accounts: list[str]) -> bool:
        async with self._pnl_lock:
            await self.ensure_connected()
            if self._risk_pnl_cache_guard is not None:
                self._risk_pnl_cache_guard.require_healthy(expected_generation)
            if not self.is_connected() or self._session_generation != expected_generation:
                raise TradingValidationError("Broker session changed before P&L cancellation")
            if self._generic_pnl_poisoned_generation == expected_generation:
                raise TradingValidationError("P&L observation requires reconnect")
            accounts = list(await self.managed_accounts())
            if (not self.is_connected() or self._session_generation != expected_generation
                    or accounts != expected_accounts or account not in accounts):
                raise TradingValidationError("Broker session changed before P&L cancellation")
            candidates = self._ib.pnl(account) if con_id is None else self._ib.pnlSingle(account, conId=con_id)
            matches = [item for item in candidates if item.account == account and item.modelCode == model_code
                       and (con_id is None or item.conId == con_id)]
            if len(matches) > 1:
                raise TradingValidationError("Ambiguous broker P&L subscription")
            if not matches:
                return False
            key = (account, model_code) if con_id is None else (account, model_code, con_id)
            wrapper = self._ib.wrapper
            key_map = wrapper.pnlKey2ReqId if con_id is None else wrapper.pnlSingleKey2ReqId
            object_map = wrapper.reqId2PnL if con_id is None else wrapper.reqId2PnlSingle
            req_id = key_map.get(key)
            if req_id is None or object_map.get(req_id) is not matches[0]:
                self._generic_pnl_poisoned_generation = expected_generation
                raise TradingValidationError("P&L subscription identity changed; reconnect before retrying")
            failed = False
            try:
                if con_id is None:
                    self._ib.cancelPnL(account, model_code)
                else:
                    self._ib.cancelPnLSingle(account, model_code, con_id)
            except Exception:
                self._generic_pnl_poisoned_generation = expected_generation
                failed = True
            if failed:
                raise TradingValidationError("P&L cancellation failed; reconnect before retrying")
            if not self.is_connected() or self._session_generation != expected_generation:
                raise TradingValidationError("Broker session changed during P&L cancellation")
            return True

    async def news_providers(self) -> list[object]:
        timeout = self._settings.ib_request_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 300):
            raise TradingValidationError("News-provider request requires a finite timeout")
        try:
            await asyncio.wait_for(self.ensure_connected(), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise TradingConnectionError("News-provider connection failed or timed out") from None
        try:
            await asyncio.wait_for(self._news_providers_lock.acquire(), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise TradingConnectionError("News-provider request queue timed out") from None
        try:
            generation = self._session_generation
            broker = self._ib
            if (not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0
                    or not self.is_connected()):
                raise TradingConnectionError("News-provider request requires a connected broker session")
            if self._news_providers_broker is None:
                self._news_providers_broker = broker
            elif self._news_providers_broker is not broker:
                raise TradingConnectionError("News-provider client changed; create a new client")
            if self._news_providers_poisoned_generation == generation:
                raise TradingConnectionError("News-provider request unavailable until reconnect")
            decoder = broker.client.decoder
            if self._news_providers_decoder is not decoder:
                previous = self._news_providers_decoder_guard
                if previous is not None and previous.intact():
                    previous.decoder.handlers[_NewsProvidersDecoderGuard._MESSAGE_ID] = previous.original
                guard = _NewsProvidersDecoderGuard(decoder)
                decoder.handlers[_NewsProvidersDecoderGuard._MESSAGE_ID] = guard.decode
                self._news_providers_decoder = decoder
                self._news_providers_decoder_guard = guard
            guard = self._news_providers_decoder_guard
            if guard is None or not guard.intact():
                self._news_providers_poisoned_generation = generation
                raise TradingConnectionError("News-provider decoder changed; reconnect before retrying")
            if guard.poisoned and self._news_providers_poisoned_generation != generation:
                guard.poisoned = False
            key = "newsProviders"
            if key in broker.wrapper._futures or key in broker.wrapper._results:
                raise TradingConnectionError("News-provider request already in progress")
            guard.failed = False
            guard.in_request = True
            request = None
            future = None
            try:
                request = broker.reqNewsProvidersAsync()
                future = broker.wrapper._futures.get(key)
                rows = await asyncio.wait_for(request, timeout=timeout)
                if rows is None or guard.failed or not guard.intact():
                    raise TradingConnectionError("Broker returned malformed news-provider data")
                if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
                    raise TradingConnectionError("Broker session changed during news-provider request")
                return list(rows)
            except asyncio.CancelledError:
                self._news_providers_poisoned_generation = generation
                guard.poisoned = True
                raise
            except Exception:
                self._news_providers_poisoned_generation = generation
                guard.poisoned = True
                raise TradingConnectionError("News-provider request failed; reconnect before retrying") from None
            finally:
                guard.in_request = False
                if future is not None and broker.wrapper._futures.get(key) is future:
                    broker.wrapper._endReq(key, success=False)
        finally:
            self._news_providers_lock.release()

    async def historical_news(
        self,
        *,
        con_id: int,
        provider_codes: list[str],
        start_date_time: str,
        end_date_time: str,
        total_results: int,
    ) -> list[object]:
        timeout = self._settings.ib_request_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 300):
            raise TradingValidationError("Historical-news request requires a finite timeout")
        async with self._historical_news_lock:
            await self.ensure_connected()
            generation = self._session_generation
            broker = self._ib
            guard = self._risk_market_data_decoder_guard
            if guard is None or self._historical_news_poisoned_generation == generation:
                raise TradingConnectionError("Historical-news observation requires a healthy broker session")
            if type(total_results) is not int or not 1 <= total_results <= guard._MAX_HISTORICAL_NEWS_ROWS:
                raise TradingValidationError("Historical-news result limit is invalid")

            req_id = broker.client.getReqId()
            guard.begin_news_request(req_id, total_results)
            try:
                future = broker.wrapper.startReq(req_id)
            except Exception:
                guard.finish_news_request(req_id)
                raise TradingConnectionError("Historical-news request could not be initialized") from None
            errors: list[int] = []

            def on_error(event_req_id, code, _message, _contract):
                if event_req_id == req_id:
                    errors.append(code)

            broker.errorEvent.connect(on_error)
            try:
                broker.client.reqHistoricalNews(
                    req_id,
                    con_id,
                    "+".join(code for code in provider_codes if code),
                    util.formatIBDatetime(start_date_time),
                    util.formatIBDatetime(end_date_time),
                    total_results,
                    [],
                )
                payload = await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
                guard.require_news_healthy(generation, req_id)
                if errors:
                    raise TradingConnectionError("Broker rejected the historical-news request")
                if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
                    raise TradingConnectionError("Broker session changed during historical-news request")
                result = list(payload or [])
                guard.finish_news_request(req_id)
                return result
            except asyncio.CancelledError:
                self._historical_news_poisoned_generation = generation
                guard.finish_news_request(req_id, abandoned=True)
                raise
            except asyncio.TimeoutError:
                self._historical_news_poisoned_generation = generation
                guard.finish_news_request(req_id, abandoned=True)
                raise TradingConnectionError("Broker historical-news request timed out; reconnect before retrying") from None
            except TradingConnectionError:
                self._historical_news_poisoned_generation = generation
                guard.finish_news_request(req_id, abandoned=not future.done())
                raise
            except Exception:
                self._historical_news_poisoned_generation = generation
                guard.finish_news_request(req_id, abandoned=not future.done())
                raise TradingConnectionError("Broker historical-news request failed; reconnect before retrying") from None
            finally:
                broker.errorEvent.disconnect(on_error)

    async def news_article(self, *, provider_code: str, article_id: str) -> object:
        timeout = self._settings.ib_request_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 300):
            raise TradingValidationError("News-article request requires a finite timeout")
        try:
            await asyncio.wait_for(self.ensure_connected(), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise TradingConnectionError("News-article connection failed or timed out") from None
        try:
            await asyncio.wait_for(self._news_article_lock.acquire(), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise TradingConnectionError("News-article request queue timed out") from None
        try:
            generation, broker = self._session_generation, self._ib
            if not self.is_connected() or type(generation) is not int or generation <= 0:
                raise TradingConnectionError("News-article request requires a connected broker")
            if self._news_article_poisoned_generation == generation:
                raise TradingConnectionError("News-article request unavailable until reconnect")
            decoder = broker.client.decoder
            if self._news_article_decoder is not decoder:
                previous = self._news_article_decoder_guard
                if previous is not None and previous.intact():
                    previous.decoder.handlers[_NewsArticleDecoderGuard._MESSAGE_ID] = previous.original
                guard = _NewsArticleDecoderGuard(decoder)
                decoder.handlers[_NewsArticleDecoderGuard._MESSAGE_ID] = guard.decode
                self._news_article_decoder, self._news_article_decoder_guard = decoder, guard
            guard = self._news_article_decoder_guard
            if guard is None or not guard.intact():
                self._news_article_poisoned_generation = generation
                raise TradingConnectionError("News-article decoder changed; reconnect before retrying")
            if self._news_article_guard_generation != generation:
                guard.abandoned_req_ids.clear()
                self._news_article_guard_generation = generation
            req_id = broker.client.getReqId()
            guard.failed = False
            future = broker.wrapper.startReq(req_id)
            broker.client.reqNewsArticle(req_id, provider_code, article_id, [])
            try:
                result = await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
                if guard.failed or not self.is_connected() or self._session_generation != generation:
                    self._news_article_poisoned_generation = generation
                    raise TradingConnectionError("Broker returned an invalid news-article response")
                return result
            except asyncio.CancelledError:
                self._news_article_poisoned_generation = generation
                guard.abandoned_req_ids.add(req_id)
                raise
            except asyncio.TimeoutError:
                self._news_article_poisoned_generation = generation
                guard.abandoned_req_ids.add(req_id)
                raise TradingConnectionError(
                    "Broker news-article request timed out; reconnect before retrying"
                ) from None
            finally:
                broker.wrapper._futures.pop(req_id, None)
                broker.wrapper._results.pop(req_id, None)
        finally:
            self._news_article_lock.release()

    async def qualify_stock_contract(
        self,
        *,
        symbol: str,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
    ) -> Contract:
        return await self.qualify_contract(
            InstrumentContractSpec(
                instrument_type="stock",
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            )
        )

    async def stock_quote(
        self,
        *,
        symbol: str,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
    ) -> QuoteResult:
        return await self.market_quote(
            InstrumentContractSpec(
                instrument_type="stock",
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            )
        )

    async def market_quote(self, spec: InstrumentContractSpec) -> QuoteResult:
        return await get_product_adapter(spec.instrument_type).market_quote(self, spec)

    async def historical_bars(
        self,
        spec: InstrumentContractSpec,
        *,
        timeframe: str,
        duration: str,
        what_to_show: str,
        use_rth: bool,
    ) -> list[object]:
        return await get_product_adapter(spec.instrument_type).historical_bars(
            self,
            spec,
            timeframe=timeframe,
            duration=duration,
            what_to_show=what_to_show,
            use_rth=use_rth,
        )

    async def _request_contract_details(self, contract: Contract) -> list[ContractDetails]:
        timeout = self._settings.ib_request_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 300):
            raise TradingValidationError("Contract details request requires a finite timeout")

        async with self._contract_details_lock:
            await self.ensure_connected()
            generation = self._session_generation
            broker = self._ib
            if generation in self._contract_details_pending_generations:
                raise TradingConnectionError(
                    "Previous contract details request is still draining from the broker"
                )
            if not self.is_connected() or type(generation) is not int or generation <= 0:
                raise TradingConnectionError("Contract details session is unavailable")

            decoder = broker.client.decoder
            handlers = decoder.handlers
            message_ids = _CONTRACT_DETAILS_MESSAGE_IDS
            originals = {message_id: handlers.get(message_id) for message_id in message_ids}
            if any(not callable(handler) for handler in originals.values()):
                raise TradingConnectionError("Contract details decoder is unavailable")

            decoder_errors: list[bool] = []
            callback_count = 0
            overflow = False
            callback_lock = threading.Lock()
            request_id: int | None = None
            request = None
            keep_guards = False
            guards = {}
            for message_id, original in originals.items():
                def guarded(fields, _original=original):
                    nonlocal callback_count, overflow
                    if not _contract_details_frame_is_bounded(fields):
                        decoder_errors.append(True)
                        return None
                    try:
                        callback_request_id = int(fields[1])
                    except (IndexError, TypeError, ValueError):
                        decoder_errors.append(True)
                        return None
                    if request_id is not None and callback_request_id != request_id:
                        return _original(fields)
                    try:
                        with callback_lock:
                            if callback_count >= _MAX_CONTRACT_DETAILS_CALLBACKS:
                                overflow = True
                                return None
                            callback_count += 1
                            return _original(fields)
                    except Exception:
                        # Decoder.interpret normally logs and swallows callback
                        # errors, including the raw broker fields. Preserve the
                        # failure without exposing the payload or accepting a
                        # partial contract-details result.
                        decoder_errors.append(True)
                        return None

                guards[message_id] = guarded

            try:
                for message_id, guarded in guards.items():
                    handlers[message_id] = guarded
                request = broker.reqContractDetailsAsync(contract)
                if isinstance(request, asyncio.Future):
                    request_id = next((key for key, future in broker.wrapper._futures.items()
                                       if future is request), None)
                result = await asyncio.wait_for(asyncio.shield(request), timeout=timeout)
                if decoder_errors:
                    raise TradingConnectionError("Broker returned malformed contract-details data")
                if overflow:
                    raise TradingValidationError(
                        "Broker returned more than 512 contract details; narrow the query"
                    )
                if any(handlers.get(message_id) is not guarded
                       for message_id, guarded in guards.items()):
                    raise TradingConnectionError("Contract details decoder changed during request")
                if (not self.is_connected() or self._session_generation != generation
                        or self._ib is not broker):
                    raise TradingConnectionError("Broker session changed during contract details request")
                return list(result or [])
            except asyncio.CancelledError:
                if isinstance(request, asyncio.Future) and not request.done():
                    keep_guards = True
                    self._contract_details_pending_generations.add(generation)
                    request.add_done_callback(
                        lambda _future: self._restore_contract_details_guards(
                            handlers, guards, originals, generation
                        )
                    )
                raise
            except asyncio.TimeoutError:
                if isinstance(request, asyncio.Future) and not request.done():
                    keep_guards = True
                    self._contract_details_pending_generations.add(generation)
                    request.add_done_callback(
                        lambda _future: self._restore_contract_details_guards(
                            handlers, guards, originals, generation
                        )
                    )
                raise TradingConnectionError(
                    "Broker contract details request failed or timed out"
                ) from None
            except TradingValidationError:
                raise
            except TradingConnectionError:
                raise
            except Exception:
                raise TradingConnectionError("Broker contract details request failed or timed out") from None
            finally:
                if not keep_guards:
                    for message_id, guarded in guards.items():
                        if handlers.get(message_id) is guarded:
                            handlers[message_id] = originals[message_id]

    def _restore_contract_details_guards(self, handlers, guards, originals, generation: int) -> None:
        for message_id, guarded in guards.items():
            if handlers.get(message_id) is guarded:
                handlers[message_id] = originals[message_id]
        self._contract_details_pending_generations.discard(generation)

    async def contract_details(self, contract: Contract) -> ContractDetails | None:
        details = await self._request_contract_details(contract)
        if not details:
            return None
        return details[0]

    async def market_rule(self, market_rule_id: int):
        """Observe a rule once per client; cached metadata never authorizes orders."""
        if self._market_rule_observer is None:
            from app.services.market_rule_observer import MarketRuleObserver
            self._market_rule_observer = MarketRuleObserver(self)
        return await self._market_rule_observer.observe(market_rule_id)

    async def market_depth_venues(self):
        timeout = self._settings.ib_request_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not 0 < timeout <= 300 or not math.isfinite(timeout)):
            raise TradingValidationError("Market-depth venue request requires a finite timeout")
        # IBKR does not attach a request ID to this response. A late response
        # after timeout/cancellation must never satisfy a later request.
        async with self._depth_venues_lock:
            await self.ensure_connected()
            generation = self._session_generation
            broker = self._ib
            if self._depth_venues_broker is None:
                self._depth_venues_broker = broker
            elif self._depth_venues_broker is not broker:
                raise TradingValidationError("Market-depth client changed; create a new client")
            if self._depth_venues_poisoned_generation == generation:
                raise TradingValidationError("Market-depth venue request unavailable until reconnect")
            decoder = broker.client.decoder
            if self._depth_venues_decoder is not decoder:
                previous = self._depth_venues_decoder_guard
                if previous is not None and previous.intact():
                    previous.decoder.handlers[_MarketDepthVenueDecoderGuard._MESSAGE_ID] = previous.original
                guard = _MarketDepthVenueDecoderGuard(decoder)
                decoder.handlers[_MarketDepthVenueDecoderGuard._MESSAGE_ID] = guard.decode
                self._depth_venues_decoder = decoder
                self._depth_venues_decoder_guard = guard
            guard = self._depth_venues_decoder_guard
            if guard is None or not guard.intact():
                self._depth_venues_poisoned_generation = generation
                raise TradingValidationError("Market-depth venue decoder changed; reconnect before retrying")
            if guard.poisoned and self._depth_venues_poisoned_generation != generation:
                # The prior session's socket has been replaced; no uncorrelated
                # callback from it can be matched to this new request.
                guard.poisoned = False
            key = "mktDepthExchanges"
            if key in broker.wrapper._futures or key in broker.wrapper._results:
                raise TradingValidationError("Market-depth venue request already in progress")
            guard.failed = False
            guard.in_request = True
            try:
                rows = await asyncio.wait_for(broker.reqMktDepthExchangesAsync(),
                                              timeout=timeout)
                if rows is None or guard.failed or not guard.intact():
                    raise ValueError("Broker returned no venue response")
            except asyncio.CancelledError:
                self._depth_venues_poisoned_generation = generation
                guard.poisoned = True
                raise
            except Exception:
                self._depth_venues_poisoned_generation = generation
                guard.poisoned = True
            else:
                if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
                    raise TradingValidationError("Broker session changed during market-depth venue request")
                return list(rows)
            finally:
                guard.in_request = False
            raise TradingValidationError("Market-depth venue request failed; reconnect before retrying")

    def _on_symbol_samples(self, req_id, descriptions):
        if req_id not in self._symbol_search_used_ids:
            self._symbol_search_original(req_id, descriptions)
            return
        pending = self._symbol_search_pending.get(req_id)
        if pending is not None and self._symbol_search_wrapper._futures.get(req_id) is pending[0]:
            self._symbol_search_original(req_id, descriptions)
        # Owned IDs without our matching pending future are tombstones. In
        # particular, a late symbol reply must not finish a foreign future.

    def _decode_symbol_samples_frame(self, fields):
        """Bound broker symbol results before the SDK allocates contract rows."""
        try:
            if not isinstance(fields, (list, tuple)) or len(fields) < 2 or len(fields[1]) > 10:
                raise ValueError
            req_id = int(fields[1])
        except (IndexError, TypeError, ValueError, OverflowError):
            # A frame with no usable request identity could belong to the one
            # active serialized search, so fail that observation closed.
            self._symbol_search_decode_errors.update(self._symbol_search_pending)
            return None

        owned = req_id in self._symbol_search_used_ids
        if owned and (req_id not in self._symbol_search_pending
                      or req_id in self._symbol_search_decode_errors):
            return None
        if not _symbol_samples_frame_is_bounded(fields, self._symbol_search_decoder.serverVersion):
            if owned:
                self._symbol_search_decode_errors.add(req_id)
            return None
        try:
            return self._symbol_search_original_decoder(fields)
        except Exception:
            # Decoder.interpret otherwise logs the entire frame and suppresses
            # the parser error. Retain only a bounded request ID failure bit.
            if owned:
                self._symbol_search_decode_errors.add(req_id)
            return None

    async def search_stock_symbols(self, pattern: str):
        timeout = self._settings.ib_request_timeout_seconds
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not 0 < timeout <= 300 or not math.isfinite(timeout)):
            raise TradingValidationError("Symbol search requires a finite timeout")
        async with self._symbol_search_lock:
            await self.ensure_connected()
            generation = self._session_generation
            broker = self._ib
            if self._symbol_search_broker is None:
                self._symbol_search_broker = broker
                self._symbol_search_wrapper = broker.wrapper
                self._symbol_search_original = broker.wrapper.symbolSamples
                self._symbol_search_decoder = broker.client.decoder
                self._symbol_search_original_decoder = self._symbol_search_decoder.handlers.get(
                    _SYMBOL_SAMPLES_MESSAGE_ID
                )
                if not callable(self._symbol_search_original_decoder):
                    raise TradingConnectionError("Symbol search decoder is unavailable")
                self._symbol_search_decoder.handlers[
                    _SYMBOL_SAMPLES_MESSAGE_ID
                ] = self._decode_symbol_samples_frame
                broker.wrapper.symbolSamples = self._on_symbol_samples
            elif (self._symbol_search_broker is not broker or self._symbol_search_wrapper is not broker.wrapper
                    or broker.wrapper.symbolSamples != self._on_symbol_samples
                    or broker.client.decoder is not self._symbol_search_decoder
                    or self._symbol_search_decoder.handlers.get(
                        _SYMBOL_SAMPLES_MESSAGE_ID
                    ) != self._decode_symbol_samples_frame):
                raise TradingValidationError("Symbol search client changed; create a new client")
            wrapper = broker.wrapper
            if self._symbol_search_generation != generation:
                self._symbol_search_generation = generation
                for old_id, (old_future, old_result) in self._symbol_search_pending.items():
                    if wrapper._futures.get(old_id) is old_future:
                        wrapper._endReq(old_id)
                    elif old_id not in wrapper._futures and wrapper._results.get(old_id) is old_result:
                        wrapper._results.pop(old_id, None)
                self._symbol_search_pending.clear()
                # Late replies can survive reconnect; never reuse an ID for this client object.
            for old_id, (old_future, old_result) in list(self._symbol_search_pending.items()):
                if wrapper._futures.get(old_id) is not old_future:
                    if old_id not in wrapper._futures and wrapper._results.get(old_id) is old_result:
                        wrapper._results.pop(old_id, None)
                    self._symbol_search_pending.pop(old_id, None)
            if len(self._symbol_search_pending) >= 64 or len(self._symbol_search_used_ids) >= 4096:
                raise TradingConnectionError("Symbol search pending limit or lifetime limit reached; create a new client")
            loop = asyncio.get_running_loop()
            if self._last_symbol_search_at is not None:
                delay = 1.05 - (loop.time() - self._last_symbol_search_at)
                if delay > 0:
                    await asyncio.sleep(delay)
            if (not self.is_connected() or self._session_generation != generation or self._ib is not broker
                    or broker.wrapper is not wrapper or wrapper.symbolSamples != self._on_symbol_samples
                    or broker.client.decoder is not self._symbol_search_decoder
                    or self._symbol_search_decoder.handlers.get(
                        _SYMBOL_SAMPLES_MESSAGE_ID
                    ) != self._decode_symbol_samples_frame):
                raise TradingValidationError("Broker session changed during symbol search")
            req_id = broker.client.getReqId()
            if (not isinstance(req_id, int) or isinstance(req_id, bool) or not 0 <= req_id < 2_147_483_647
                    or req_id in wrapper._futures or req_id in wrapper._results or req_id in self._symbol_search_used_ids):
                raise TradingConnectionError("Invalid broker symbol search request identity")
            self._symbol_search_used_ids.add(req_id)
            future = wrapper.startReq(req_id)
            result_slot = wrapper._results[req_id]
            self._symbol_search_pending[req_id] = (future, result_slot)
            self._last_symbol_search_at = loop.time()
            failed = False
            timed_out = False
            try:
                broker.client.reqMatchingSymbols(req_id, pattern)
                result = await asyncio.wait_for(future, timeout=timeout)
                if req_id in self._symbol_search_decode_errors:
                    failed = True
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                timed_out = True
            except Exception:
                failed = True
            finally:
                if wrapper._futures.get(req_id) is not future:
                    if req_id not in wrapper._futures and wrapper._results.get(req_id) is result_slot:
                        wrapper._results.pop(req_id, None)
                    self._symbol_search_pending.pop(req_id, None)
            if timed_out:
                raise TradingConnectionError("Broker symbol search timed out")
            if failed:
                raise TradingConnectionError("Broker symbol search failed")
            if (not self.is_connected() or self._session_generation != generation or self._ib is not broker
                    or broker.wrapper is not wrapper or wrapper.symbolSamples != self._on_symbol_samples
                    or broker.client.decoder is not self._symbol_search_decoder
                    or self._symbol_search_decoder.handlers.get(
                        _SYMBOL_SAMPLES_MESSAGE_ID
                    ) != self._decode_symbol_samples_frame):
                raise TradingValidationError("Broker session changed during symbol search")
            if result is None:
                raise TradingConnectionError("Broker symbol search returned no response")
            return list(result)

    async def discover_contracts(self, query: ContractDiscoveryRequest) -> list[ContractDetails]:
        timeout = self._settings.ib_request_timeout_seconds
        if not math.isfinite(timeout) or not 0 < timeout <= 300:
            raise TradingValidationError("Contract discovery requires a finite timeout between 0 and 300 seconds")
        contract = Contract(
            secType=query.sec_type.upper(), conId=query.con_id, symbol=query.symbol.upper(),
            exchange=query.exchange.upper(), currency=query.currency.upper(),
            primaryExchange=query.primary_exchange.upper(), localSymbol=query.local_symbol,
            tradingClass=query.trading_class, lastTradeDateOrContractMonth=query.expiry,
            strike=query.strike, right=query.right.upper(), multiplier=query.multiplier,
            secIdType=query.sec_id_type.upper(), secId=query.sec_id, includeExpired=query.include_expired,
            description=query.description, issuerId=query.issuer_id,
            comboLegsDescrip=query.combo_legs_description,
            deltaNeutralContract=(DeltaNeutralContract(conId=query.delta_neutral.con_id, delta=query.delta_neutral.delta,
                                  price=query.delta_neutral.price) if query.delta_neutral is not None else None),
            comboLegs=[ComboLeg(conId=leg.con_id, ratio=leg.ratio, action=leg.action,
                                exchange=leg.exchange, openClose=leg.open_close,
                                shortSaleSlot=leg.short_sale_slot, designatedLocation=leg.designated_location,
                                exemptCode=leg.exempt_code) for leg in query.combo_legs],
        )
        details = await self._request_contract_details(contract)
        return details

    def _paper_whatif_binding(self, account: str) -> tuple[int, str]:
        configured = self._settings.ib_paper_account
        if (not self._settings.enable_paper_margin_preview or self._settings.ib_target_mode != "paper"
                or not self._settings.ib_read_only or self._settings.allow_paper_orders or self._settings.allow_live_orders
                or self._connected_mode != "paper" or not self.is_connected()
                or type(self._session_generation) is not int or self._session_generation <= 0
                or not isinstance(configured, str) or not configured.startswith("DU") or configured != account):
            raise TradingValidationError("Paper margin preview requires opt-in, disabled order submission, a read-only Paper session and configured DU account")
        if list(self._ib.managedAccounts()) != [account]:
            raise TradingValidationError("Paper preview requires the configured sole managed account")
        return self._session_generation, account

    async def paper_margin_preview(self, query: PaperMarginPreviewRequest) -> tuple[Contract, OrderState]:
        # This API sends only IBKR what-if requests; it never calls the ordinary
        # order submission path. It is opt-in and confined to an explicit DU
        # Paper account with read-only bridge configuration.
        if not self._settings.enable_paper_margin_preview:
            raise TradingValidationError("Paper margin preview is disabled")
        # Snapshot and revalidate caller data before any await or broker request.
        query = PaperMarginPreviewRequest.model_validate(query.model_dump(mode="python"))
        async with self._paper_whatif_lock:
            await self.ensure_connected()
            broker = self._ib
            binding = self._paper_whatif_binding(query.account)
            if self._ib is not broker:
                raise TradingValidationError("Broker session changed during Paper preview preparation")
            generation = binding[0]
            if self._paper_whatif_poisoned_generation == generation:
                raise TradingConnectionError("Paper margin preview requires a broker reconnect before retrying")
            if query.quantity > self._settings.max_order_quantity or abs(query.limit_price) >= 1e100:
                raise TradingValidationError("Paper preview quantity or price is outside configured bounds")
            details = await self.discover_contracts(ContractDiscoveryRequest(con_id=query.con_id, exchange=query.exchange))
            if self._ib is not broker or self._paper_whatif_binding(query.account) != binding or self._ib is not broker:
                raise TradingValidationError("Broker session changed during Paper preview preparation")
            matches = [item for item in details if item.contract is not None
                       and type(item.contract.conId) is int and item.contract.conId == query.con_id]
            if len(matches) != 1:
                raise TradingValidationError("Contract ID did not resolve to exactly one broker contract")
            detail = matches[0]
            contract = copy.deepcopy(detail.contract)
            # Trust the uniquely qualified broker contract's advertised LMT
            # order types instead of a closed secType allowlist. This keeps
            # new IBKR products previewable without implying product-aware
            # risk or execution support. These types are discovery-only or
            # need leg-aware handling that the broker what-if path lacks.
            sec_type = getattr(contract, "secType", None)
            if type(sec_type) is not str or not sec_type.strip():
                raise TradingValidationError("Broker contract details do not confirm a security type")
            sec_type = sec_type.strip().upper()
            if sec_type in {"BAG", "CONTFUT", "FUT+CONTFUT", "NEWS"}:
                raise TradingValidationError("This contract type is not supported for Paper margin preview")
            raw_order_types = getattr(detail, "orderTypes", None)
            if type(raw_order_types) is not str or len(raw_order_types) > 8192:
                raise TradingValidationError("Broker contract details do not confirm bounded order-type support")
            order_types = {
                item.strip().upper()
                for item in raw_order_types.split(",")
                if item.strip()
            }
            if "LMT" not in order_types:
                raise TradingValidationError("Broker contract details do not confirm LMT order support")
            if sec_type != "FUT" and query.limit_price <= 0:
                raise TradingValidationError("A positive limit price is required for this contract type")
            venue = query.exchange.upper()
            raw_venues = getattr(detail, "validExchanges", None)
            if type(raw_venues) is not str or len(raw_venues) > 8192:
                raise TradingValidationError("Broker contract details do not confirm bounded venue support")
            venues = {item.strip().upper() for item in raw_venues.split(",") if item.strip()}
            if not venues or venue not in venues:
                raise TradingValidationError("Requested venue is not confirmed by broker contract details")
            contract.exchange = venue
            now = asyncio.get_running_loop().time()
            if self._paper_whatif_last_request is not None and now - self._paper_whatif_last_request < 15:
                raise TradingValidationError("Paper margin previews are rate limited; retry later")
            order = Order(action=query.action, totalQuantity=query.quantity, orderType="LMT", lmtPrice=query.limit_price,
                          account=query.account, whatIf=True, transmit=True, tif="DAY")
            req_id = broker.client.getReqId()
            future = broker.wrapper.startReq(req_id, contract)
            errors: list[int] = []
            def on_error(event_req_id, code, _message, _contract):
                if event_req_id == req_id:
                    errors.append(code)
            broker.errorEvent.connect(on_error)
            try:
                if (self._ib is not broker or self._paper_whatif_binding(query.account) != binding
                        or self._ib is not broker or order.whatIf is not True
                        or order.transmit is not True or order.account != binding[1] or order.orderType != "LMT"
                        or order.action != query.action or order.totalQuantity != query.quantity
                        or order.lmtPrice != query.limit_price or order.tif != "DAY"
                        or type(contract.conId) is not int or contract.conId != query.con_id or contract.exchange != venue):
                    raise TradingValidationError("Paper preview binding, contract or what-if order changed")
                self._paper_whatif_last_request = now
                # This call mirrors ib_async's whatIfOrderAsync implementation;
                # whatIf=True is mandatory on the actual object sent to IBKR.
                broker.client.placeOrder(req_id, contract, order)
                state = await asyncio.wait_for(future, timeout=self._settings.ib_request_timeout_seconds)
                if errors or not isinstance(state, OrderState):
                    raise TradingConnectionError("Broker did not return a valid Paper margin preview")
                if self._ib is not broker or self._paper_whatif_binding(query.account) != binding or self._ib is not broker:
                    raise TradingValidationError("Broker session changed during Paper margin preview")
                return contract, copy.deepcopy(state)
            except (asyncio.CancelledError, asyncio.TimeoutError, TradingConnectionError, TradingValidationError):
                # An in-flight broker what-if cannot be safely correlated after
                # uncertainty until reconnect. It never authorizes trading.
                self._paper_whatif_poisoned_generation = generation
                raise
            except Exception:
                self._paper_whatif_poisoned_generation = generation
                raise TradingConnectionError("Paper margin preview failed; reconnect before retrying") from None
            finally:
                broker.errorEvent.disconnect(on_error)

    async def generic_contract_quote(self, *, con_id: int, exchange: str) -> tuple[Contract, ContractDetails, Ticker, str]:
        await self.ensure_connected()
        generation = self._session_generation
        broker = self._ib
        details = await self.discover_contracts(ContractDiscoveryRequest(con_id=con_id, exchange=exchange))
        if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
            raise TradingValidationError("Broker session changed during contract quote")
        matches = [item for item in details if item.contract is not None and item.contract.conId == con_id]
        if len(matches) != 1:
            raise ValueError("Contract ID did not resolve to exactly one broker contract")
        contract_details = matches[0]
        contract = contract_details.contract
        if contract.secType in {"BAG", "CONTFUT", *DISCOVERY_ONLY_SEC_TYPES}:
            raise ValueError("Generic quotes do not support BAG, continuous futures, or discovery-only selectors")
        contract.exchange = exchange.upper()

        def has_quote(ticker: Ticker) -> bool:
            values = generic_quote_values(ticker)
            return any(values[name] is not None for name in ("bid", "ask", "last", "close"))

        ticker = await self.request_market_data(contract, market_data_type=1, signed_quotes=True)
        if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
            raise TradingValidationError("Broker session changed during contract quote")
        if not has_quote(ticker):
            ticker = await self.request_market_data(contract, market_data_type=3, signed_quotes=True)
        if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
            raise TradingValidationError("Broker session changed during contract quote")
        return contract, contract_details, ticker, self.ticker_data_mode(ticker) if has_quote(ticker) else "unavailable"

    async def combo_contract_quote(
        self, query: ComboQuoteRequest
    ) -> tuple[Contract, Ticker, str, str | None, list[Contract], list[tuple[Ticker, str, str | None]]]:
        await self.ensure_connected()
        generation = self._session_generation
        broker = self._ib
        # A BAG conId alone does not identify its legs. Preserve the explicit
        # ordered leg definition and resolve every individual conId first.
        resolved_legs: list[Contract] = []
        for leg in query.legs:
            details = await self.discover_contracts(ContractDiscoveryRequest(
                con_id=leg.con_id, exchange=leg.exchange.upper()))
            if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
                raise TradingValidationError("Broker session changed during combination leg qualification")
            matches = [item.contract for item in details
                       if item.contract is not None
                       and type(getattr(item.contract, "conId", None)) is int
                       and item.contract.conId == leg.con_id]
            if len(matches) != 1:
                raise TradingValidationError("Combination leg did not resolve to exactly one broker contract")
            resolved = matches[0]
            sec_type = getattr(resolved, "secType", None)
            if (type(sec_type) is not str or not sec_type.strip() or len(sec_type) > 24
                    or sec_type.strip().upper() in {"BAG", "CONTFUT", "FUT+CONTFUT", "NEWS"}):
                raise TradingValidationError("Combination leg is not an individual market-data contract")
            for name, limit in (("symbol", 128), ("currency", 12), ("localSymbol", 128),
                                ("tradingClass", 64), ("lastTradeDateOrContractMonth", 8),
                                ("right", 4), ("multiplier", 24)):
                value = getattr(resolved, name, "")
                if type(value) is not str or len(value) > limit:
                    raise TradingValidationError("Broker returned invalid bounded combination-leg identity")
            strike = getattr(resolved, "strike", 0)
            if (isinstance(strike, bool) or not isinstance(strike, (int, float))
                    or not math.isfinite(strike)):
                raise TradingValidationError("Broker returned invalid combination-leg strike")
            resolved_legs.append(resolved)

        contract = Contract(secType="BAG", symbol=query.symbol.upper(), currency=query.currency.upper(),
                            exchange=query.exchange.upper(), comboLegs=[
            ComboLeg(conId=leg.con_id, ratio=leg.ratio, action=leg.action, exchange=leg.exchange.upper(),
                     openClose=leg.open_close, shortSaleSlot=leg.short_sale_slot,
                     designatedLocation=leg.designated_location, exemptCode=leg.exempt_code)
            for leg in query.legs])
        errors = []
        ticker = await self.request_market_data(contract, market_data_type=1, signed_quotes=True, require_sized_sides=True)
        if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
            raise TradingValidationError("Broker session changed during combination quote")
        errors.extend(getattr(ticker, "_etrader_market_data_errors", []))
        if not self.combo_ticker_has_value(ticker):
            ticker = await self.request_market_data(contract, market_data_type=3, signed_quotes=True, require_sized_sides=True)
            if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
                raise TradingValidationError("Broker session changed during combination quote")
            errors.extend(getattr(ticker, "_etrader_market_data_errors", []))
        if self.combo_ticker_has_value(ticker):
            return contract, ticker, self.ticker_data_mode(ticker), None, resolved_legs, []
        note = (f"IB market data error code {errors[-1][0]}" if errors
                else "IB did not return a sized combination bid or ask before timeout")
        # Some products/venues do not publish a BAG quote even when individual
        # legs are observable. Keep these independent observations separate;
        # never synthesize a combo price from them.
        leg_quotes: list[tuple[Ticker, str, str | None]] = []
        for leg in resolved_legs:
            leg_errors: list[tuple[int, str]] = []
            observed = await self.request_market_data(
                leg, market_data_type=1, signed_quotes=True, require_sized_sides=True)
            if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
                raise TradingValidationError("Broker session changed during combination leg quote")
            leg_errors.extend(getattr(observed, "_etrader_market_data_errors", []))
            mode = self.ticker_data_mode(observed)
            if not self.combo_ticker_has_value(observed):
                observed = await self.request_market_data(
                    leg, market_data_type=3, signed_quotes=True, require_sized_sides=True)
                if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
                    raise TradingValidationError("Broker session changed during combination leg quote")
                leg_errors.extend(getattr(observed, "_etrader_market_data_errors", []))
                mode = self.ticker_data_mode(observed)
            if not self.combo_ticker_has_value(observed):
                leg_note = (f"IB market data error code {leg_errors[-1][0]}" if leg_errors
                            else "IB did not return a sized leg bid or ask before timeout")
                mode = "unavailable"
            else:
                leg_note = None
            leg_quotes.append((observed, mode, leg_note))
        return contract, ticker, "unavailable", note, resolved_legs, leg_quotes


    async def combo_contract_history(self, query: ComboHistoryRequest):
        await self.ensure_connected()
        generation = self._session_generation
        broker = self._ib
        contract = Contract(secType="BAG", symbol=query.symbol.upper(), currency=query.currency.upper(),
                            exchange=query.exchange.upper(), comboLegs=[
            ComboLeg(conId=leg.con_id, ratio=leg.ratio, action=leg.action, exchange=leg.exchange.upper(),
                     openClose=leg.open_close, shortSaleSlot=leg.short_sale_slot,
                     designatedLocation=leg.designated_location, exemptCode=leg.exempt_code)
            for leg in query.legs])
        bars = await self.request_historical_bars(contract, symbol=contract.symbol, timeframe=query.timeframe,
                    duration=query.duration, what_to_show=query.what_to_show.upper(), use_rth=query.use_rth)
        if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
            raise TradingValidationError("Broker session changed during combination history")
        return contract, bars

    async def generic_contract_history(self, query: GenericHistoryRequest):
        await self.ensure_connected()
        generation = self._session_generation
        broker = self._ib
        details = await self.discover_contracts(query.contract)
        if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
            raise TradingValidationError("Broker session changed during historical request")
        contracts = [item.contract for item in details if item.contract is not None]
        if len(contracts) != 1:
            raise ValueError("Historical request must resolve to exactly one broker contract")
        contract = contracts[0]
        if (not contract.secType or (query.contract.sec_type and contract.secType != query.contract.sec_type.upper())
                or (query.contract.con_id and contract.conId != query.contract.con_id)):
            raise TradingValidationError("Resolved contract identity does not match the requested identity")
        if contract.secType == "BAG":
            raise ValueError("Generic history does not yet support combination contracts")
        if contract.secType in DISCOVERY_ONLY_SEC_TYPES:
            raise ValueError("Discovery-only selectors do not support generic contract history")
        if contract.secType == "CONTFUT" and query.contract.sec_type.upper() != "CONTFUT":
            raise ValueError("Continuous futures history requires explicit CONTFUT security type")
        bars = await self.request_historical_bars(
            contract, symbol=contract.symbol, timeframe=query.timeframe, duration=query.duration,
            what_to_show=query.what_to_show.upper(), use_rth=query.use_rth,
        )
        if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
            raise TradingValidationError("Broker session changed during historical request")
        return contract, bars

    async def option_chains(self, query: OptionChainRequest):
        timeout = self._settings.ib_request_timeout_seconds
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 300:
            raise TradingValidationError("Option chain requires a finite timeout")
        try:
            await asyncio.wait_for(self.ensure_connected(), timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            failure = True
        else:
            failure = False
        if failure:
            raise TradingConnectionError("Option chain connection failed")
        generation, broker = self._session_generation, self._ib
        if type(generation) is not int or generation <= 0 or not self.is_connected():
            raise TradingValidationError("A stable broker session is required")
        details = await self.discover_contracts(ContractDiscoveryRequest(
            con_id=query.underlying_con_id, exchange=query.underlying_exchange))
        if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
            raise TradingValidationError("Broker session changed during option chain discovery")
        if (len(details) != 1 or getattr(details[0], "contract", None) is None
                or type(details[0].contract.conId) is not int or details[0].contract.conId != query.underlying_con_id):
            raise TradingValidationError("Underlying ID did not resolve to exactly one broker contract")
        underlying = details[0].contract
        if not isinstance(underlying.secType, str) or not underlying.secType or not isinstance(underlying.symbol, str) or not underlying.symbol:
            raise TradingValidationError("Underlying contract identity is incomplete")
        if underlying.secType.upper() == "FUT" and not query.futures_options_exchange:
            raise TradingValidationError("Futures options require futures_options_exchange")
        if self._option_chain_observer is None:
            from app.services.option_chain_observer import OptionChainObserver
            self._option_chain_observer = OptionChainObserver(self)
        chains = await self._option_chain_observer.observe(underlying, query.futures_options_exchange.upper(), generation)
        if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
            raise TradingValidationError("Broker session changed during option chain discovery")
        return underlying, chains

    async def request_historical_bars(
        self,
        contract: Contract,
        *,
        symbol: str,
        timeframe: str,
        duration: str,
        what_to_show: str,
        use_rth: bool,
    ) -> list[object]:
        timeout = self._settings.ib_request_timeout_seconds
        if not math.isfinite(timeout) or not 0 < timeout <= 300:
            raise TradingValidationError("Historical requests require a finite timeout between 0 and 300 seconds")
        await self.ensure_connected()
        generation, broker = self._session_generation, self._ib

        def check_session():
            if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
                raise TradingValidationError("Broker session changed during historical request")
        symbol = getattr(contract, "symbol", None) or symbol or "?"
        exchange = getattr(contract, "exchange", None) or "?"
        primary_exchange = getattr(contract, "primaryExchange", None)

        async def fetch(*, market_data_type: int) -> list[object]:
            check_session()
            captured_errors: list[tuple[int, int, bool]] = []

            def on_error(
                event_req_id: int,
                error_code: int,
                error_string: str,
                _contract: Contract | None,
            ) -> None:
                if error_code not in {162, 200, 354, 10089, 10167}:
                    return
                self._logger.warning(
                    "Historical bars event error req_id=%s code=%s",
                    event_req_id,
                    error_code,
                )
                captured_errors.append((event_req_id, error_code,
                                        self._HISTORICAL_IP_CONFLICT_FRAGMENT in error_string))

            self._logger.info(
                "Requesting historical bars con_id=%s market_data_type=%s",
                getattr(contract, "conId", 0),
                market_data_type,
            )
            broker.reqMarketDataType(market_data_type)
            broker.errorEvent.connect(on_error)
            try:
                bars = await broker.reqHistoricalDataAsync(
                    contract,
                    endDateTime="",
                    durationStr=duration,
                    barSizeSetting=timeframe,
                    whatToShow=what_to_show,
                    useRTH=use_rth,
                    formatDate=1,
                    keepUpToDate=False,
                    timeout=self._settings.ib_request_timeout_seconds,
                )
            finally:
                broker.errorEvent.disconnect(on_error)
            check_session()
            if self._risk_market_data_decoder_guard is not None:
                self._risk_market_data_decoder_guard.require_historical_healthy(generation)
            normalized = list(bars or [])
            self._logger.info(
                "Historical bars response symbol=%s exchange=%s primary_exchange=%s market_data_type=%s bar_count=%s",
                symbol,
                exchange,
                primary_exchange,
                market_data_type,
                len(normalized),
            )
            request_id = getattr(bars, 'reqId', None)
            matching = [(code, ip_conflict) for event_id, code, ip_conflict in captured_errors
                        if request_id is not None and event_id == request_id]
            # These request errors terminate or invalidate the historical query.
            # ib_async can resolve its request future with bars already collected,
            # so never expose those rows as a complete successful result.
            invalidating = [(code, ip_conflict) for code, ip_conflict in matching
                            if code in self._INVALIDATING_HISTORICAL_ERROR_CODES]
            if invalidating or (not normalized and matching):
                code, ip_conflict = (invalidating or matching)[-1]
                raise HistoricalBarsBrokerError(code, ip_conflict=ip_conflict)
            return normalized

        failures: list[str] = []
        for mode in (1, 3):
            try:
                bars = await fetch(market_data_type=mode)
            except HistoricalBarsBrokerError as exc:
                check_session()
                failures.append(str(exc))
                continue
            except TradingValidationError:
                raise
            except Exception:
                check_session()
                # Exceptions may contain broker payloads or account information.
                failures.append("Historical request failed; broker details withheld")
                continue
            if bars:
                return bars
            failures.append("Broker returned no historical bars")
        raise ValueError("Unable to load historical bars: " + "; ".join(failures))

    async def place_order(
        self,
        *,
        instrument_type: InstrumentType = InstrumentType.STOCK,
        symbol: str,
        action: str,
        quantity: float,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
        order_type: str,
        limit_price: float | None,
        stop_price: float | None,
        time_in_force: str,
        expected_binding: tuple[int, str],
        expected_con_id: int,
        broker_reference: str,
        market_quote_times: tuple[datetime | None, datetime | None] | None = None,
        account_observed_at: datetime | None = None,
        fx_quote_times: tuple[tuple[int, datetime | None, datetime | None], ...] | None = None,
    ) -> Trade:
        await self._require_paper_order_binding(expected_binding)
        binding = expected_binding
        return await get_product_adapter(instrument_type).place_order(
            self,
            InstrumentContractSpec(
                instrument_type=instrument_type,
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            ),
            action=action,
            quantity=quantity,
            order_type=order_type,
            limit_price=limit_price,
            stop_price=stop_price,
            time_in_force=time_in_force,
            binding=binding,
            expected_con_id=expected_con_id,
            broker_reference=broker_reference,
            market_quote_times=market_quote_times,
            account_observed_at=account_observed_at,
            fx_quote_times=fx_quote_times,
        )

    async def place_bracket_order(
        self,
        *,
        instrument_type: InstrumentType = InstrumentType.STOCK,
        symbol: str,
        action: str,
        quantity: float,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
        entry_limit_price: float,
        take_profit_price: float,
        stop_loss_price: float,
        time_in_force: str,
        expected_binding: tuple[int, str],
        expected_con_id: int,
        broker_reference: str,
        account_observed_at: datetime | None = None,
        fx_quote_times: tuple[tuple[int, datetime | None, datetime | None], ...] | None = None,
    ) -> list[Trade]:
        await self._require_paper_order_binding(expected_binding)
        binding = expected_binding
        return await get_product_adapter(instrument_type).place_bracket_order(
            self,
            InstrumentContractSpec(
                instrument_type=instrument_type,
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            ),
            action=action,
            quantity=quantity,
            entry_limit_price=entry_limit_price,
            take_profit_price=take_profit_price,
            stop_loss_price=stop_loss_price,
            time_in_force=time_in_force,
            binding=binding,
            expected_con_id=expected_con_id,
            broker_reference=broker_reference,
            account_observed_at=account_observed_at,
            fx_quote_times=fx_quote_times,
        )

    async def place_position_exit_oca(
        self,
        *,
        instrument_type: InstrumentType = InstrumentType.STOCK,
        symbol: str,
        quantity: float,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
        take_profit_price: float,
        stop_loss_price: float,
        time_in_force: str,
        expected_binding: tuple[int, str],
        expected_con_id: int,
        broker_reference: str,
    ) -> tuple[str, Trade, Trade]:
        from app.services.oca_safety import require_verified_oca_controls
        require_verified_oca_controls(broker_reference, expected_binding)
        await self._require_paper_order_binding(expected_binding)
        binding = expected_binding
        return await get_product_adapter(instrument_type).place_position_exit_oca(
            self,
            InstrumentContractSpec(
                instrument_type=instrument_type,
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            ),
            quantity=quantity,
            take_profit_price=take_profit_price,
            stop_loss_price=stop_loss_price,
            time_in_force=time_in_force,
            binding=binding,
            expected_con_id=expected_con_id,
            broker_reference=broker_reference,
        )

    async def cancel_paper_orders(self, *, binding: tuple[int, str], order_id: int | None = None) -> list[Trade]:
        """Request cancellations only for unambiguously owned paper-session orders.

        A successful call means requests were sent, not that IB confirmed them.
        If a later request fails, earlier requests cannot be rolled back.
        """
        await self._require_paper_order_binding(binding)
        trades = list(self._ib.openTrades())
        if order_id is not None:
            trades = [trade for trade in trades if trade.order.orderId == order_id]
            if len(trades) != 1:
                raise ValueError("Order ID did not resolve to exactly one visible open order")
        if any(not trade.order.account or trade.order.account != binding[1] for trade in trades):
            raise TradingValidationError("Open orders include missing or mismatched account identity; no cancellation requested")
        client_id = getattr(getattr(self._ib, "client", None), "clientId", None)
        if not isinstance(client_id, int) or any(getattr(trade.order, "clientId", None) != client_id for trade in trades):
            raise TradingValidationError("Open orders include another or unknown API client; no cancellation requested")
        if len({trade.order.orderId for trade in trades}) != len(trades):
            raise TradingValidationError("Open orders have ambiguous IDs; no cancellation requested")
        results = []
        for trade in trades:
            try:
                current_binding = self._paper_order_binding()
            except TradingValidationError as exc:
                raise TradingValidationError(
                    "Broker session unavailable during cancellation; earlier requests may have been sent"
                ) from exc
            if current_binding != binding:
                raise TradingValidationError("Broker session changed during cancellation; earlier requests may have been sent")
            execution_guard.assert_owned()
            execution_guard.mark_effect_possible()
            try:
                result = self._ib.cancelOrder(trade.order)
            except Exception as exc:
                raise TradingValidationError(
                    "Cancellation request failed; earlier requests may have been sent, check broker state"
                ) from exc
            if result is None:
                raise TradingValidationError("Cancellation was sent but outcome is unknown; check broker state")
            results.append(result)
        return results

    async def replace_order(
        self,
        *,
        order_id: int,
        quantity: float | None,
        limit_price: float | None,
        stop_price: float | None,
        time_in_force: str | None,
        expected_binding: tuple[int, str],
    ) -> Trade:
        raise TradingValidationError("Order replacement is blocked until broker modification acknowledgement and risk checks are verified")

    async def request_market_data(self, contract: Contract, *, market_data_type: int, signed_quotes: bool = False,
                                  require_sized_sides: bool = False) -> Ticker:
        async with self._market_data_lock:
            return await self._request_market_data(contract, market_data_type=market_data_type, signed_quotes=signed_quotes,
                                                   require_sized_sides=require_sized_sides)

    async def _request_market_data(self, contract: Contract, *, market_data_type: int, signed_quotes: bool = False,
                                   require_sized_sides: bool = False) -> Ticker:
        await self.ensure_connected()
        generation = self._session_generation
        if self._risk_market_data_decoder_guard is not None:
            self._risk_market_data_decoder_guard.require_healthy(generation)
        contract_id = getattr(contract, "conId", 0)
        self._logger.info(
            "Requesting market data con_id=%s market_data_type=%s",
            contract_id,
            market_data_type,
        )
        # ib_async caches tickers by contract even after cancellation. Detach the
        # old object before subscribing so late ticks and stale prices/Greeks from
        # an earlier request cannot be mistaken for this observation.
        wrapper = self._ib.wrapper
        cached = wrapper.tickers.get(hash(contract))
        if cached is not None:
            if any(cached in active for active in wrapper.ticker2ReqId.values()):
                raise TradingValidationError("Market data subscription already active for this contract")
            wrapper.tickers.pop(hash(contract), None)
        self._ib.reqMarketDataType(market_data_type)
        try:
            ticker = self._ib.reqMktData(contract, "", False, False)
        except Exception:
            self._logger.warning(
                "reqMktData failed con_id=%s market_data_type=%s",
                contract_id,
                market_data_type,
            )
            raise TradingConnectionError("Broker market data request failed") from None
        ticker.marketDataType = market_data_type
        req_id = self._ib.wrapper.ticker2ReqId.get("mktData", {}).get(ticker)
        captured_errors: list[tuple[int, str]] = []
        # A Ticker may be reused by ib_async. Only ticks observed on this
        # subscription can establish a side's local receipt time.
        ticker._etrader_bid_received_at = None
        ticker._etrader_ask_received_at = None
        ticker._etrader_bid_received_price = None
        ticker._etrader_ask_received_price = None

        def on_tick(updated):
            if any(tick.tickType in {66, 67, 68, 75} for tick in updated.ticks):
                updated.marketDataType = 3
            if self.ticker_data_mode(updated) != "live":
                updated._etrader_bid_received_at = None
                updated._etrader_ask_received_at = None
                updated._etrader_bid_received_price = None
                updated._etrader_ask_received_price = None
                return
            now = datetime.now(UTC)
            for tick in updated.ticks:
                if tick.tickType == 1:
                    updated._etrader_bid_received_at = now
                    updated._etrader_bid_received_price = tick.price
                elif tick.tickType == 2:
                    updated._etrader_ask_received_at = now
                    updated._etrader_ask_received_price = tick.price

        ticker.updateEvent.connect(on_tick)

        def on_error(event_req_id: int, error_code: int, error_string: str, _contract: Contract | None):
            if event_req_id != req_id:
                return
            self._logger.warning(
                "Market data event error con_id=%s req_id=%s code=%s",
                contract_id,
                req_id,
                error_code,
            )
            captured_errors.append((error_code, "Broker details withheld"))

        self._ib.errorEvent.connect(on_error)
        deadline = asyncio.get_running_loop().time() + self._settings.ib_market_data_timeout_seconds
        try:
            while True:
                if self._risk_market_data_decoder_guard is not None:
                    self._risk_market_data_decoder_guard.require_healthy(generation)
                if ((self.combo_ticker_has_value(ticker) if require_sized_sides else
                     any(generic_quote_values(ticker)[name] is not None for name in ("bid", "ask", "last", "close")) if signed_quotes else self.ticker_has_value(ticker)) and
                    (market_data_type != 1 or (ticker._etrader_bid_received_at is not None
                                               and ticker._etrader_ask_received_at is not None))):
                    self._logger.info(
                        "Market data resolved con_id=%s req_id=%s market_data_type=%s data_mode=%s bid=%s ask=%s last=%s close=%s",
                        contract_id,
                        req_id,
                        market_data_type,
                        self.ticker_data_mode(ticker),
                        ticker.bid,
                        ticker.ask,
                        ticker.last,
                        ticker.close,
                    )
                    return copy.copy(ticker)

                if captured_errors:
                    setattr(ticker, "_etrader_market_data_errors", list(captured_errors))
                    if any(code in self._NONFATAL_MARKET_DATA_ERROR_CODES for code, _ in captured_errors):
                        self._logger.info(
                            "Market data returning after nonfatal error con_id=%s req_id=%s market_data_type=%s errors=%s",
                            contract_id,
                            req_id,
                            market_data_type,
                            captured_errors,
                        )
                        return copy.copy(ticker)

                if asyncio.get_running_loop().time() >= deadline:
                    if captured_errors:
                        setattr(ticker, "_etrader_market_data_errors", list(captured_errors))
                    self._logger.warning(
                        "Market data timed out con_id=%s req_id=%s market_data_type=%s errors=%s bid=%s ask=%s last=%s close=%s",
                        contract_id,
                        req_id,
                        market_data_type,
                        captured_errors,
                        ticker.bid,
                        ticker.ask,
                        ticker.last,
                        ticker.close,
                    )
                    return copy.copy(ticker)

                await asyncio.sleep(0.2)
        finally:
            ticker.updateEvent.disconnect(on_tick)
            self._ib.errorEvent.disconnect(on_error)
            try:
                self._ib.cancelMktData(contract)
            except Exception:
                self._logger.warning(
                    "cancelMktData failed con_id=%s req_id=%s",
                    contract_id,
                    req_id,
                )

    async def request_delayed_market_data_with_retry(
        self,
        contract: Contract,
        *,
        symbol: str,
        attempts: int = 3,
        backoff_seconds: float = 0.35,
    ) -> Ticker:
        last_ticker: Ticker | None = None
        for attempt in range(1, attempts + 1):
            self._logger.info(
                "Requesting delayed market data attempt symbol=%s exchange=%s primary_exchange=%s attempt=%s/%s",
                symbol,
                contract.exchange,
                getattr(contract, "primaryExchange", None),
                attempt,
                attempts,
            )
            last_ticker = await self.request_market_data(contract, market_data_type=3)
            if self.ticker_has_value(last_ticker):
                if attempt > 1:
                    self._logger.info(
                        "Recovered delayed market data for symbol=%s on retry %s/%s",
                        symbol,
                        attempt,
                        attempts,
                    )
                return last_ticker
            captured_errors = getattr(last_ticker, "_etrader_market_data_errors", [])
            if captured_errors:
                code, _ = captured_errors[-1]
                raise ValueError(
                    f"Market data error {code} for symbol={symbol} "
                    f"(exchange={contract.exchange}, primaryExchange={getattr(contract, 'primaryExchange', None)}); "
                    "broker details withheld"
                )
            if attempt < attempts:
                self._logger.warning(
                    "Empty delayed market data for symbol=%s on attempt %s/%s; retrying",
                    symbol,
                    attempt,
                    attempts,
                )
                await asyncio.sleep(backoff_seconds * attempt)

        raise ValueError(
            f"Market data returned no usable prices for symbol={symbol} "
            f"(exchange={contract.exchange}, primaryExchange={getattr(contract, 'primaryExchange', None)})"
        )

    @staticmethod
    def ticker_has_value(ticker: Ticker) -> bool:
        for value in (ticker.bid, ticker.ask, ticker.last, ticker.close):
            if isinstance(value, (int, float)) and math.isfinite(float(value)) and value > 0:
                return True
        return False

    @staticmethod
    def combo_ticker_has_value(ticker: Ticker) -> bool:
        return any(isinstance(price, (int, float)) and not isinstance(price, bool)
                   and math.isfinite(float(price)) and abs(price) < 1e100
                   and isinstance(size, (int, float)) and not isinstance(size, bool)
                   and math.isfinite(float(size)) and 0 < size < 1e100
                   for price, size in ((ticker.bid, ticker.bidSize), (ticker.ask, ticker.askSize)))

    @staticmethod
    def ticker_data_mode(ticker: Ticker) -> str:
        market_data_type = getattr(ticker, "marketDataType", None)
        if market_data_type == 1:
            return "live"
        if market_data_type in {2, 3, 4}:
            return "delayed"
        return "unknown"

    async def qualify_contract(self, spec: InstrumentContractSpec) -> Contract:
        return await get_product_adapter(spec.instrument_type).qualify_contract(self, spec)
