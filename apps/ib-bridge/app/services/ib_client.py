import asyncio
import copy
import dataclasses
import logging
import math
from collections import OrderedDict
from decimal import Decimal
from datetime import UTC, datetime
from typing import Literal, TypedDict
from ib_async import AccountValue, ComboLeg, Contract, ContractDetails, DeltaNeutralContract, Fill, IB, Order, OrderState, PnL, PnLSingle, PortfolioItem, Position, StartupFetch, StartupFetchALL, Ticker, Trade, util
from ib_async._requests import ReqIdKey, SingletonKey, WhatIfKey

from app.core.config import Settings
from app.core.contract_types import DISCOVERY_ONLY_SEC_TYPES
from app.core.event_contracts import EVENT_CONTRACT_ALIASES, is_event_contract
from app.core.error_privacy import connection_failure_category
from app.core.errors import PreSendAccountObservationRejected, PreSendFxObservationRejected, PreSendQuoteRejected, TradingConnectionError, TradingValidationError
from app.core.instrument_types import InstrumentType
from app.models.trading import ComboHistoryRequest, ComboQuoteRequest, ContractDiscoveryRequest, GenericHistoryRequest, InstrumentContractSpec, OptionChainRequest, PaperMarginPreviewRequest
from app.services.products.quote_values import generic_quote_values
from app.services.products.event_contracts import quote_context as event_contract_quote_context
from app.services.products.registry import get_product_adapter
from app.services import execution_guard
from app.services.startup_sync_guard import guard_startup_sync
from app.services.bounded_execution_collector import BoundedExecutions, observe_isolated_executions
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard
from app.services.risk_open_order_cache_guard import _valid_open_order, _valid_order_status


_MAX_CONTRACT_DETAILS_CALLBACKS = 512
_MAX_CONTRACT_DETAILS_FRAME_CHARS = 16_384
_MAX_SYMBOL_SAMPLE_DESCRIPTIONS = 4_096
_MAX_SYMBOL_SAMPLE_TYPES_PER_DESCRIPTION = 128
_MAX_SYMBOL_SAMPLE_TYPES_PER_FRAME = 16_384
_MAX_SYMBOL_SAMPLE_FRAME_CHARS = 4_194_304
_MAX_DEPTH_VENUES = 4_096
_MAX_DEPTH_VENUE_FRAME_CHARS = 1_048_576
_MAX_NEWS_PROVIDER_ROWS = 512
_MAX_NEWS_PROVIDER_FRAME_CHARS = 262_144
_MAX_NEWS_ARTICLE_CHARS = 1_048_576
_CONTRACT_DETAILS_MESSAGE_IDS = (10, 18)  # contractDetails, bondContractDetails
_SYMBOL_SAMPLES_MESSAGE_ID = 79  # symbolSamples


def _valid_symbol_samples_proto(proto) -> bool:
    if not proto.HasField("reqId") or not 0 <= proto.reqId < 2_147_483_647:
        return False
    if len(proto.contractDescriptions) > _MAX_SYMBOL_SAMPLE_DESCRIPTIONS:
        return False
    total_types = 0
    for description in proto.contractDescriptions:
        if not description.HasField("contract"):
            return False
        contract = description.contract
        strings = (contract.symbol, contract.secType, contract.lastTradeDateOrContractMonth,
                   contract.right, contract.exchange, contract.primaryExch,
                   contract.currency, contract.localSymbol, contract.tradingClass,
                   contract.secIdType, contract.secId, contract.description, contract.issuerId,
                   contract.comboLegsDescrip, contract.lastTradeDate)
        if (not contract.secType or any(not isinstance(value, str) or len(value) > 256 for value in strings)
                or len(contract.comboLegs) > 100):
            return False
        count = len(description.derivativeSecTypes)
        total_types += count
        if (count > _MAX_SYMBOL_SAMPLE_TYPES_PER_DESCRIPTION
                or total_types > _MAX_SYMBOL_SAMPLE_TYPES_PER_FRAME
                or any(not isinstance(value, str) or len(value) > 64 for value in description.derivativeSecTypes)):
            return False
    return True


class _NewsArticleDecoderGuard:
    """Bound article bodies before the SDK materializes NewsArticle."""

    _MESSAGE_ID = 83

    def __init__(self, decoder) -> None:
        self.decoder = decoder
        self.failed = False
        self.proto_guard = ProtobufDecoderGuard(
            decoder, (self._MESSAGE_ID,), validators={self._MESSAGE_ID: self._valid},
            max_payload_bytes={self._MESSAGE_ID: _MAX_NEWS_ARTICLE_CHARS + 256},
            on_failure=lambda _message_id: setattr(self, "failed", True),
        )

    @staticmethod
    def _valid(proto):
        return (proto.HasField("reqId") and 0 <= proto.reqId < 2_147_483_647
                and proto.HasField("articleType") and proto.articleType in (0, 1)
                and proto.HasField("articleText") and len(proto.articleText) <= _MAX_NEWS_ARTICLE_CHARS)

    def intact(self) -> bool:
        return self.proto_guard.intact()

    def restore(self) -> None:
        self.proto_guard.restore()


class _MarketDepthVenueDecoderGuard:
    """Bound the uncorrelated market-depth venue list before SDK allocation."""

    _MESSAGE_ID = 80

    def __init__(self, decoder) -> None:
        self.decoder = decoder
        self.failed = False
        self.poisoned = False
        self.proto_guard = ProtobufDecoderGuard(
            decoder, (self._MESSAGE_ID,), validators={self._MESSAGE_ID: self._valid},
            max_payload_bytes={self._MESSAGE_ID: _MAX_DEPTH_VENUE_FRAME_CHARS},
            on_failure=lambda _message_id: setattr(self, "failed", True),
        )

    @staticmethod
    def _valid(proto):
        if len(proto.depthMarketDataDescriptions) > _MAX_DEPTH_VENUES:
            return False
        for item in proto.depthMarketDataDescriptions:
            if any(len(getattr(item, name)) > 256 for name in
                   ("exchange", "secType", "listingExch", "serviceDataType")):
                return False
            if item.HasField("aggGroup") and item.aggGroup < 0:
                return False
        return True

    def intact(self) -> bool:
        return self.proto_guard.intact()

    def restore(self) -> None:
        self.proto_guard.restore()


class _NewsProvidersDecoderGuard:
    """Bound the request-ID-less news-provider catalog before SDK allocation."""

    _MESSAGE_ID = 85

    def __init__(self, decoder) -> None:
        self.decoder = decoder
        self.failed = False
        self.poisoned = False
        self.proto_guard = ProtobufDecoderGuard(
            decoder, (self._MESSAGE_ID,), validators={self._MESSAGE_ID: self._valid},
            max_payload_bytes={self._MESSAGE_ID: _MAX_NEWS_PROVIDER_FRAME_CHARS},
            on_failure=lambda _message_id: setattr(self, "failed", True),
        )

    @staticmethod
    def _valid(proto):
        if len(proto.newsProviders) > _MAX_NEWS_PROVIDER_ROWS:
            return False
        return all(len(item.providerCode) <= 128 and len(item.providerName) <= 512
                   and bool(item.providerCode) for item in proto.newsProviders)

    def intact(self) -> bool:
        return self.proto_guard.intact()

    def restore(self) -> None:
        self.proto_guard.restore()


def _contract_details_value_is_bounded(value: object, *, depth: int = 0,
                                       budget: list[int] | None = None,
                                       chars: list[int] | None = None) -> bool:
    """Bound decoded contract metadata before it enters request caches."""
    budget = [0] if budget is None else budget
    chars = [0] if chars is None else chars
    budget[0] += 1
    if budget[0] > 2_048 or depth > 8:
        return False
    if value is None or type(value) is bool:
        return True
    if type(value) is int:
        return -(2**63) <= value < 2**63
    if type(value) is float:
        return math.isfinite(value)
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, str):
        chars[0] += len(value)
        return len(value) <= _MAX_CONTRACT_DETAILS_FRAME_CHARS and chars[0] <= _MAX_CONTRACT_DETAILS_FRAME_CHARS
    if isinstance(value, (list, tuple)):
        return len(value) <= _MAX_CONTRACT_DETAILS_CALLBACKS and all(
            _contract_details_value_is_bounded(item, depth=depth + 1, budget=budget, chars=chars)
            for item in value
        )
    if dataclasses.is_dataclass(value):
        return all(
            _contract_details_value_is_bounded(getattr(value, field.name), depth=depth + 1,
                                               budget=budget, chars=chars)
            for field in dataclasses.fields(value)
        )
    # ib_async contract details should consist only of dataclasses, primitive
    # values and bounded sequences. Unknown shapes are rejected closed.
    return False


class _ContractDetailsCallbackGuard:
    """Bound ib_async 3.x protobuf contract callbacks before request caching."""

    def __init__(self, wrapper, decoder, generation: int) -> None:
        self.wrapper = wrapper
        self.decoder = decoder
        self.generation = generation
        self.original_details = wrapper.contractDetails
        self.original_bond_details = wrapper.bondContractDetails
        self.original_end = wrapper.contractDetailsEnd
        self.original_process = decoder.processProtoBuf
        self.request_id: int | None = None
        self.request_key = None
        self.callback_count = 0
        self.malformed = False
        self.overflow = False

        def details(req_id, item):
            if req_id != self.request_id:
                return self.original_details(req_id, item)
            if (type(req_id) is not int or not 0 <= req_id < 2_147_483_647 or not isinstance(item, ContractDetails)
                    or not _contract_details_value_is_bounded(item)):
                self.malformed = True
                return None
            if self.callback_count >= _MAX_CONTRACT_DETAILS_CALLBACKS:
                self.overflow = True
                return None
            self.callback_count += 1
            return self.original_details(req_id, item)

        def bond_details(req_id, item):
            if req_id != self.request_id:
                return self.original_bond_details(req_id, item)
            if (type(req_id) is not int or not 0 <= req_id < 2_147_483_647 or not isinstance(item, ContractDetails)
                    or not _contract_details_value_is_bounded(item)):
                self.malformed = True
                return None
            if self.callback_count >= _MAX_CONTRACT_DETAILS_CALLBACKS:
                self.overflow = True
                return None
            self.callback_count += 1
            return self.original_bond_details(req_id, item)

        def end(req_id):
            if req_id != self.request_id:
                return self.original_end(req_id)
            if self.malformed:
                self.wrapper.requests.set_error(self.request_key, TradingConnectionError(
                    "Broker returned malformed contract-details data"))
                return None
            if self.overflow:
                self.wrapper.requests.set_error(self.request_key, TradingValidationError(
                    "Broker returned more than 512 contract details; narrow the query"))
                return None
            return self.original_end(req_id)

        def process_proto_buf(message_id, payload):
            if (message_id in _CONTRACT_DETAILS_MESSAGE_IDS and self.request_id is not None
                    and (not isinstance(payload, bytes) or len(payload) > _MAX_CONTRACT_DETAILS_FRAME_CHARS)):
                self.malformed = True
                return None
            return self.original_process(message_id, payload)

        self.details_callback = details
        self.bond_details_callback = bond_details
        self.end_callback = end
        self.process_callback = process_proto_buf
        wrapper.contractDetails = details
        wrapper.bondContractDetails = bond_details
        wrapper.contractDetailsEnd = end
        decoder.processProtoBuf = process_proto_buf

    def bind_request(self, request) -> None:
        for pending in self.wrapper.requests:
            if pending.future is request:
                request_id = getattr(pending.key, "reqId", None)
                if type(request_id) is int and 0 <= request_id < 2_147_483_647:
                    self.request_id = request_id
                    self.request_key = pending.key
                    return
        if isinstance(request, asyncio.Future):
            raise TradingConnectionError("Contract details request identity is unavailable")

    def intact(self) -> bool:
        return (self.wrapper.contractDetails is self.details_callback
                and self.wrapper.bondContractDetails is self.bond_details_callback
                and self.wrapper.contractDetailsEnd is self.end_callback
                and self.decoder.processProtoBuf is self.process_callback)

    def restore(self) -> None:
        if self.wrapper.contractDetails is self.details_callback:
            self.wrapper.contractDetails = self.original_details
        if self.wrapper.bondContractDetails is self.bond_details_callback:
            self.wrapper.bondContractDetails = self.original_bond_details
        if self.wrapper.contractDetailsEnd is self.end_callback:
            self.wrapper.contractDetailsEnd = self.original_end
        if self.decoder.processProtoBuf is self.process_callback:
            self.decoder.processProtoBuf = self.original_process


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
        self._ticker_metadata: OrderedDict[Ticker, dict[str, object]] = OrderedDict()
        self._symbol_search_lock = asyncio.Lock()
        self._symbol_search_broker = None
        self._symbol_search_wrapper = None
        self._symbol_search_original = None
        self._symbol_search_decoder = None
        self._symbol_search_proto_guard = None
        self._last_symbol_search_at: float | None = None
        self._symbol_search_generation: int | None = None
        self._symbol_search_pending: dict[int, tuple[object, object]] = {}
        self._symbol_search_abandoned_ids: set[int] = set()
        self._symbol_search_used_ids: set[int] = set()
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

    @property
    def market_data_observation_healthy(self) -> bool | None:
        if not self.is_connected():
            return None
        if self._risk_market_data_decoder_guard is None:
            return False
        return self._risk_market_data_decoder_guard.healthy()

    @property
    def market_data_decoder_failure_message_id(self) -> int | None:
        guard = self._risk_market_data_decoder_guard
        if guard is None or not guard.failed:
            return None
        return guard.failed_message_id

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
                # Restore in reverse install order so each guard is on top of
                # the decoder hook chains when it unhooks.
                if self._risk_market_data_decoder_guard is not None:
                    self._risk_market_data_decoder_guard.restore()
                    self._risk_market_data_decoder_guard = None
                if self._risk_pnl_cache_guard is not None:
                    self._risk_pnl_cache_guard.restore()
                    self._risk_pnl_cache_guard = None
                if self._risk_open_order_cache_guard is not None:
                    self._risk_open_order_cache_guard.restore()
                    self._risk_open_order_cache_guard = None
                if self._risk_execution_cache_guard is not None:
                    self._risk_execution_cache_guard.restore()
                    self._risk_execution_cache_guard = None
                if self._risk_position_cache_guard is not None:
                    self._risk_position_cache_guard.restore()
                    self._risk_position_cache_guard = None
                stage = "broker_api_connect_or_startup_sync"
                with guard_startup_sync(broker, is_current=lambda: self._ib is broker):
                    # Bound the complete handshake and synchronization together.
                    # ib_async's timeout applies separately to individual phases.
                    await asyncio.wait_for(
                        broker.connectAsync(
                            candidate["host"],
                            candidate["port"],
                            clientId=self._settings.ib_client_id,
                            timeout=self._settings.ib_connect_timeout_seconds,
                            readonly=self._settings.ib_read_only,
                            raiseSyncErrors=True,
                            # Historical reads use the separate bounded observer.
                            fetchFields=StartupFetchALL & ~StartupFetch.EXECUTIONS,
                        ),
                        timeout=self._settings.ib_connect_timeout_seconds,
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
        # Enforce the account-wide gate at the broker boundary as well as the
        # service layer. No internal caller may bypass unverified risk data.
        from app.services.risk.account_value_execution_gate import require_verified_account_values
        require_verified_account_values()
        from app.services.oca_safety import is_prepared_oca, require_oca_leg_terms
        if getattr(order, "ocaGroup", "") or is_prepared_oca():
            if not order_reference or getattr(order, "orderRef", "") not in ("", order_reference):
                raise TradingValidationError("OCA order reference is missing or inconsistent")
            order.orderRef = order_reference
            require_oca_leg_terms(contract, order, binding)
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
            snapshot_guard = None
            if self._risk_open_order_cache_guard is None:
                snapshot_guard = ProtobufDecoderGuard(
                    decoder, (5, 3), validators={5: _valid_open_order, 3: _valid_order_status}
                )

            try:
                before = list(broker.openTrades())
                if self._ib is not broker or self._session_generation != generation or not self.is_connected():
                    raise SessionChanged()
                snapshot = await asyncio.wait_for(broker.reqAllOpenOrdersAsync(),
                                                  timeout=self._settings.ib_request_timeout_seconds)
                if self._risk_open_order_cache_guard is not None:
                    self._risk_open_order_cache_guard.require_healthy(generation)
                elif snapshot_guard is not None and (
                    snapshot_guard.failed or not snapshot_guard.intact()
                ):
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
            finally:
                if snapshot_guard is not None:
                    snapshot_guard.restore()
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

    async def request_execution_snapshot(self, *, account: str,
                                         include_completed_orders: bool = False) -> tuple[BoundedExecutions, bool]:
        """Read bounded observations on a reserved connection to the same target."""
        if type(include_completed_orders) is not bool:
            raise ValueError("include_completed_orders must be a boolean")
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
                timeout=self._settings.ib_request_timeout_seconds,
                include_completed_orders=include_completed_orders)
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
            subscriptions = self._ib.wrapper.subscriptions
            existing_sub = (subscriptions.get_pnl(account, model_code) if con_id is None
                            else subscriptions.get_pnl_single(account, model_code, con_id))
            existing = None if existing_sub is None else (existing_sub.pnl if con_id is None
                                                           else existing_sub.pnlSingle)
            event = self._ib.pnlEvent if con_id is None else self._ib.pnlSingleEvent
            changed = asyncio.Event()
            target = None
            observed = None
            received = None
            created = False
            created_sub = None
            def on_update(value):
                nonlocal observed, received
                if value is target:
                    observed = copy.copy(value)
                    received = datetime.now(UTC)
                    changed.set()
            event.connect(on_update)
            try:
                if existing is not None:
                    target = existing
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
                    created_sub = (subscriptions.get_pnl(account, model_code) if con_id is None
                                   else subscriptions.get_pnl_single(account, model_code, con_id))
                    if (created_sub is None or (created_sub.pnl if con_id is None
                                                else created_sub.pnlSingle) is not target):
                        self._generic_pnl_poisoned_generation = generation
                        raise TradingValidationError("P&L subscription identity changed")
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
                        current_sub = (subscriptions.get_pnl(account, model_code) if con_id is None
                                       else subscriptions.get_pnl_single(account, model_code, con_id))
                        if current_sub is not None:
                            current_value = current_sub.pnl if con_id is None else current_sub.pnlSingle
                            if target is not None and (current_sub is not created_sub or current_value is not target):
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
            subscriptions = self._ib.wrapper.subscriptions
            subscription = (subscriptions.get_pnl(account, model_code) if con_id is None
                            else subscriptions.get_pnl_single(account, model_code, con_id))
            if subscription is None:
                return False
            current = subscription.pnl if con_id is None else subscription.pnlSingle
            matches = self._ib.pnl(account) if con_id is None else self._ib.pnlSingle(account, conId=con_id)
            if not any(item is current and item.account == account and item.modelCode == model_code
                       and (con_id is None or item.conId == con_id) for item in matches):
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
            if not failed:
                current_sub = (subscriptions.get_pnl(account, model_code) if con_id is None
                               else subscriptions.get_pnl_single(account, model_code, con_id))
                if current_sub is subscription:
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
                    previous.restore()
                guard = _NewsProvidersDecoderGuard(decoder)
                self._news_providers_decoder = decoder
                self._news_providers_decoder_guard = guard
            guard = self._news_providers_decoder_guard
            if guard is None or not guard.intact():
                self._news_providers_poisoned_generation = generation
                raise TradingConnectionError("News-provider decoder changed; reconnect before retrying")
            if guard.poisoned and self._news_providers_poisoned_generation != generation:
                guard.poisoned = False
                guard.failed = False
            key = SingletonKey("newsProviders")
            if broker.wrapper.requests.answering(key):
                raise TradingConnectionError("News-provider request already in progress")
            request = None
            try:
                request = broker.reqNewsProvidersAsync()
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
            except asyncio.TimeoutError:
                self._news_providers_poisoned_generation = generation
                guard.poisoned = True
                raise TradingConnectionError("News-provider request timed out; reconnect before retrying") from None
            except Exception:
                self._news_providers_poisoned_generation = generation
                guard.poisoned = True
                raise TradingConnectionError("News-provider request failed; reconnect before retrying") from None
            finally:
                if request is not None and request.cancelled():
                    self._news_providers_poisoned_generation = generation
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
            request_key = ReqIdKey(req_id) if type(req_id) is int and 0 <= req_id < 2_147_483_647 else None
            if (request_key is None
                    or broker.wrapper.requests.answering(request_key)):
                raise TradingConnectionError("Historical-news request identity is invalid")
            guard.begin_news_request(req_id, total_results)
            try:
                future = broker.wrapper.requests.open(request_key, container=[]).future
            except Exception:
                guard.finish_news_request(req_id)
                raise TradingConnectionError("Historical-news request could not be initialized") from None
            errors: list[int] = []

            def on_error(event_req_id, code, _message, _contract):
                if event_req_id == req_id:
                    errors.append(code)

            broker.errorEvent.connect(on_error)
            sent = False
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
                sent = True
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
                if future is not None and not future.done():
                    if sent:
                        future.cancel("historical-news request abandoned")
                    else:
                        broker.wrapper.requests.cancel(request_key, "historical-news request not sent", sent=False)
                raise
            except asyncio.TimeoutError:
                self._historical_news_poisoned_generation = generation
                guard.finish_news_request(req_id, abandoned=True)
                if future is not None and not future.done():
                    if sent:
                        future.cancel("historical-news request timed out")
                    else:
                        broker.wrapper.requests.cancel(request_key, "historical-news request not sent", sent=False)
                raise TradingConnectionError("Broker historical-news request timed out; reconnect before retrying") from None
            except TradingConnectionError:
                self._historical_news_poisoned_generation = generation
                guard.finish_news_request(req_id, abandoned=not future.done())
                if future is not None and not future.done():
                    if sent:
                        future.cancel("historical-news request failed")
                    else:
                        broker.wrapper.requests.cancel(request_key, "historical-news request not sent", sent=False)
                raise
            except Exception:
                self._historical_news_poisoned_generation = generation
                guard.finish_news_request(req_id, abandoned=not future.done())
                if future is not None and not future.done():
                    if sent:
                        future.cancel("historical-news request failed")
                    else:
                        broker.wrapper.requests.cancel(request_key, "historical-news request not sent", sent=False)
                try:
                    guard.require_news_healthy(generation, req_id)
                except TradingConnectionError:
                    raise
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
                    previous.restore()
                guard = _NewsArticleDecoderGuard(decoder)
                self._news_article_decoder, self._news_article_decoder_guard = decoder, guard
            guard = self._news_article_decoder_guard
            if guard is None or not guard.intact():
                self._news_article_poisoned_generation = generation
                raise TradingConnectionError("News-article decoder changed; reconnect before retrying")
            if self._news_article_guard_generation != generation:
                guard.failed = False
                self._news_article_guard_generation = generation
            guard.failed = False
            future = broker.reqNewsArticleAsync(provider_code, article_id, [])
            try:
                result = await asyncio.wait_for(future, timeout=timeout)
                if guard.failed or not self.is_connected() or self._session_generation != generation:
                    self._news_article_poisoned_generation = generation
                    raise TradingConnectionError("Broker returned an invalid news-article response")
                return result
            except asyncio.CancelledError:
                self._news_article_poisoned_generation = generation
                raise
            except asyncio.TimeoutError:
                self._news_article_poisoned_generation = generation
                raise TradingConnectionError(
                    "Broker news-article request timed out; reconnect before retrying"
                ) from None
            except TradingConnectionError:
                self._news_article_poisoned_generation = generation
                raise
            except Exception:
                self._news_article_poisoned_generation = generation
                raise TradingConnectionError("Broker news-article request failed; reconnect before retrying") from None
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

            guard = _ContractDetailsCallbackGuard(broker.wrapper, broker.client.decoder, generation)
            request = None
            keep_guards = False
            try:
                request = broker.reqContractDetailsAsync(contract)
                guard.bind_request(request)
                result = await asyncio.wait_for(asyncio.shield(request), timeout=timeout)
                if not guard.intact():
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
                        lambda _future: self._restore_contract_details_guards(guard, generation)
                    )
                raise
            except asyncio.TimeoutError:
                if isinstance(request, asyncio.Future) and not request.done():
                    keep_guards = True
                    self._contract_details_pending_generations.add(generation)
                    request.add_done_callback(
                        lambda _future: self._restore_contract_details_guards(guard, generation)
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
                    guard.restore()

    def _restore_contract_details_guards(self, guard, generation: int) -> None:
        guard.restore()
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
                    previous.restore()
                guard = _MarketDepthVenueDecoderGuard(decoder)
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
                guard.failed = False
            key = SingletonKey("mktDepthExchanges")
            if broker.wrapper.requests.answering(key):
                raise TradingValidationError("Market-depth venue request already in progress")
            guard.failed = False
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
            raise TradingValidationError("Market-depth venue request failed; reconnect before retrying")

    def _on_symbol_samples(self, req_id, descriptions):
        if req_id not in self._symbol_search_used_ids:
            self._symbol_search_original(req_id, descriptions)
            return
        pending = self._symbol_search_pending.get(req_id)
        if pending is not None:
            request = self._symbol_search_wrapper.requests.get(pending[1])
            if request is not None and request.future is pending[0]:
                self._symbol_search_original(req_id, descriptions)
                return
        if req_id in self._symbol_search_abandoned_ids:
            # Consume exactly one RequestRegistry owed answer. Its _finish
            # path discards it without settling a replacement future.
            self._symbol_search_abandoned_ids.discard(req_id)
            self._symbol_search_original(req_id, descriptions)
        # Duplicate replies for completed/retired owned IDs are tombstones.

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
                self._symbol_search_proto_guard = ProtobufDecoderGuard(
                    self._symbol_search_decoder, (_SYMBOL_SAMPLES_MESSAGE_ID,),
                    validators={_SYMBOL_SAMPLES_MESSAGE_ID: _valid_symbol_samples_proto},
                    max_payload_bytes={_SYMBOL_SAMPLES_MESSAGE_ID: _MAX_SYMBOL_SAMPLE_FRAME_CHARS},
                )
                broker.wrapper.symbolSamples = self._on_symbol_samples
            elif (self._symbol_search_broker is not broker or self._symbol_search_wrapper is not broker.wrapper
                    or broker.wrapper.symbolSamples != self._on_symbol_samples
                    or broker.client.decoder is not self._symbol_search_decoder
                    or not self._symbol_search_proto_guard.intact()
                    or self._symbol_search_proto_guard.failed):
                raise TradingValidationError("Symbol search client changed; create a new client")
            wrapper = broker.wrapper
            if self._symbol_search_generation != generation:
                self._symbol_search_generation = generation
                for old_id, (old_future, old_key) in self._symbol_search_pending.items():
                    pending = wrapper.requests.get(old_key)
                    if pending is not None and pending.future is old_future:
                        wrapper.requests.cancel(old_key, "symbol search session changed", sent=True)
                self._symbol_search_pending.clear()
                # Late replies can survive reconnect; never reuse an ID for this client object.
            for old_id, (old_future, old_key) in list(self._symbol_search_pending.items()):
                pending = wrapper.requests.get(old_key)
                if pending is None or pending.future is not old_future:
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
                    or not self._symbol_search_proto_guard.intact()
                    or self._symbol_search_proto_guard.failed):
                raise TradingValidationError("Broker session changed during symbol search")
            req_id = broker.client.getReqId()
            request_key = ReqIdKey(req_id) if type(req_id) is int and 0 <= req_id < 2_147_483_647 else None
            if (request_key is None or wrapper.requests.answering(request_key)
                    or req_id in self._symbol_search_used_ids):
                raise TradingConnectionError("Invalid broker symbol search request identity")
            self._symbol_search_used_ids.add(req_id)
            pending = wrapper.requests.open(request_key, container=[])
            future = pending.future
            self._symbol_search_pending[req_id] = (future, request_key)
            self._last_symbol_search_at = loop.time()
            failed = False
            timed_out = False
            try:
                broker.client.reqMatchingSymbols(req_id, pattern)
                result = await asyncio.wait_for(future, timeout=timeout)
                if self._symbol_search_proto_guard.failed:
                    failed = True
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                timed_out = True
            except Exception:
                failed = True
            finally:
                current = wrapper.requests.get(request_key)
                if current is not None and current.future is future and future.done():
                    wrapper.requests.cancel(request_key, "symbol search complete", sent=True)
                if timed_out and future.cancelled():
                    self._symbol_search_abandoned_ids.add(req_id)
                if future.done() or self._symbol_search_proto_guard.failed:
                    self._symbol_search_pending.pop(req_id, None)
            if timed_out:
                raise TradingConnectionError("Broker symbol search timed out")
            if failed:
                raise TradingConnectionError("Broker symbol search failed")
            if (not self.is_connected() or self._session_generation != generation or self._ib is not broker
                    or broker.wrapper is not wrapper or wrapper.symbolSamples != self._on_symbol_samples
                    or broker.client.decoder is not self._symbol_search_decoder
                    or not self._symbol_search_proto_guard.intact()
                    or self._symbol_search_proto_guard.failed):
                raise TradingValidationError("Broker session changed during symbol search")
            if result is None:
                raise TradingConnectionError("Broker symbol search returned no response")
            return list(result)

    async def discover_contracts(self, query: ContractDiscoveryRequest) -> list[ContractDetails]:
        timeout = self._settings.ib_request_timeout_seconds
        if not math.isfinite(timeout) or not 0 < timeout <= 300:
            raise TradingValidationError("Contract discovery requires a finite timeout between 0 and 300 seconds")
        contract = Contract(
            secType=query.tws_sec_type, conId=query.con_id, symbol=query.symbol.upper(),
            exchange=query.exchange.upper(), currency=query.currency.upper(),
            primaryExchange=query.primary_exchange.upper(), localSymbol=query.local_symbol,
            tradingClass=query.trading_class, lastTradeDateOrContractMonth=query.expiry,
            lastTradeDate=query.last_trade_date,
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
        if query.sec_type.upper() in EVENT_CONTRACT_ALIASES:
            details = [item for item in details
                       if item.contract is not None and is_event_contract(item.contract, item)]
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
            request_key = WhatIfKey(req_id) if type(req_id) is int and req_id > 0 else None
            if (request_key is None or req_id >= 2_147_483_647
                    or broker.wrapper.requests.answering(request_key)):
                raise TradingConnectionError("Paper margin preview request identity is invalid")
            future = broker.wrapper.requests.open(request_key, contract=contract).future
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
        errors.extend(self.market_data_errors(ticker))
        if not self.combo_ticker_has_value(ticker):
            ticker = await self.request_market_data(contract, market_data_type=3, signed_quotes=True, require_sized_sides=True)
            if not self.is_connected() or self._session_generation != generation or self._ib is not broker:
                raise TradingValidationError("Broker session changed during combination quote")
            errors.extend(self.market_data_errors(ticker))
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
        requested = query.contract
        returned_sec_type = str(contract.secType or "").upper()
        requested_sec_type = requested.sec_type.upper()
        event_details = next((item for item in details if item.contract is contract), None)
        event_context = event_contract_quote_context(contract, event_details)
        fop_event_response = (
            requested_sec_type == "FOP" and returned_sec_type == "EC"
            and event_context is not None and event_context.issuer == "CME"
        )
        exact_event_identity = True
        for request_field, contract_field in (
            ("symbol", "symbol"), ("exchange", "exchange"), ("currency", "currency"),
            ("primary_exchange", "primaryExchange"), ("local_symbol", "localSymbol"),
            ("trading_class", "tradingClass"), ("expiry", "lastTradeDateOrContractMonth"),
            ("last_trade_date", "lastTradeDate"), ("right", "right"),
            ("multiplier", "multiplier"), ("sec_id_type", "secIdType"),
            ("sec_id", "secId"), ("description", "description"), ("issuer_id", "issuerId"),
        ):
            expected = getattr(requested, request_field)
            actual = getattr(contract, contract_field, None)
            if expected and (not isinstance(actual, str) or actual.strip().upper() != expected.strip().upper()):
                exact_event_identity = False
                break
        if exact_event_identity and requested.strike:
            try:
                actual_strike = float(getattr(contract, "strike", None))
            except (TypeError, ValueError, OverflowError):
                actual_strike = math.nan
            exact_event_identity = math.isfinite(actual_strike) and actual_strike == requested.strike
        sec_type_matches = not requested_sec_type or returned_sec_type == requested_sec_type
        if not sec_type_matches and fop_event_response:
            sec_type_matches = exact_event_identity
        if (not returned_sec_type or not sec_type_matches
                or (requested.con_id and contract.conId != requested.con_id)):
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
            errors_overflowed = False

            def on_error(
                event_req_id: int,
                error_code: int,
                error_string: str,
                _contract: Contract | None,
            ) -> None:
                nonlocal errors_overflowed
                if error_code not in {162, 200, 354, 10089, 10167}:
                    return
                if len(captured_errors) >= 256:
                    errors_overflowed = True
                    return
                self._logger.warning(
                    "Historical bars event error req_id=%s code=%s",
                    event_req_id,
                    error_code,
                )
                captured_errors.append((event_req_id, error_code,
                                        isinstance(error_string, str) and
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
            if errors_overflowed:
                raise TradingValidationError("Historical error observation exceeded its safe limit")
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
        wrapper = self._ib.wrapper
        subscriptions = getattr(wrapper, "subscriptions", None)
        if subscriptions is not None:
            # ib_async 3.1 owns ticker pooling and retirement in SubscriptionRegistry.
            # A ticker in this pool has a live feeder. Reusing it would make stale
            # fields from another active stream look like this observation.
            if subscriptions.ticker_for_contract(contract) is not None:
                raise TradingValidationError("Market data subscription already active for this contract")
        else:
            # Keep compatibility with narrow test doubles and older ib_async
            # wrappers. The production dependency uses SubscriptionRegistry.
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
        if subscriptions is not None:
            subscription = subscriptions.find_market_data_for_contract(contract, "mktData")
            req_id = (subscription.reqId if subscription is not None and subscription.ticker is ticker
                      else None)
        else:
            req_id = wrapper.ticker2ReqId.get("mktData", {}).get(ticker)
        if type(req_id) is not int or not 0 <= req_id < 2_147_483_647:
            try:
                self._ib.cancelMktData(contract)
            except Exception:
                pass
            raise TradingConnectionError("Broker market data subscription identity is unavailable")
        captured_errors: list[tuple[int, str]] = []
        # A Ticker may be reused by ib_async. Only ticks observed on this
        # subscription can establish a side's local receipt time.
        metadata: dict[str, object] = {
            "bid_received_at": None, "ask_received_at": None,
            "bid_received_price": None, "ask_received_price": None, "errors": [],
        }
        self._remember_ticker_metadata(ticker, metadata)

        def on_tick(updated):
            if any(tick.tickType in {66, 67, 68, 75} for tick in updated.ticks):
                updated.marketDataType = 3
            if self.ticker_data_mode(updated) != "live":
                metadata.update(bid_received_at=None, ask_received_at=None,
                                bid_received_price=None, ask_received_price=None)
                return
            now = datetime.now(UTC)
            for tick in updated.ticks:
                if tick.tickType == 1:
                    metadata["bid_received_at"] = now
                    metadata["bid_received_price"] = tick.price
                elif tick.tickType == 2:
                    metadata["ask_received_at"] = now
                    metadata["ask_received_price"] = tick.price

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
                    (market_data_type != 1 or (metadata["bid_received_at"] is not None
                                               and metadata["ask_received_at"] is not None))):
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
                    result = copy.copy(ticker)
                    self._remember_ticker_metadata(result, metadata)
                    return result

                if captured_errors:
                    metadata["errors"] = list(captured_errors)
                    if any(code in self._NONFATAL_MARKET_DATA_ERROR_CODES for code, _ in captured_errors):
                        self._logger.info(
                            "Market data returning after nonfatal error con_id=%s req_id=%s market_data_type=%s errors=%s",
                            contract_id,
                            req_id,
                            market_data_type,
                            captured_errors,
                        )
                        result = copy.copy(ticker)
                        self._remember_ticker_metadata(result, metadata)
                        return result

                if asyncio.get_running_loop().time() >= deadline:
                    if captured_errors:
                        metadata["errors"] = list(captured_errors)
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
                    result = copy.copy(ticker)
                    self._remember_ticker_metadata(result, metadata)
                    return result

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
            captured_errors = self.market_data_errors(last_ticker)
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

    def _remember_ticker_metadata(self, ticker: Ticker, metadata: dict[str, object]) -> None:
        self._ticker_metadata[ticker] = metadata.copy()
        self._ticker_metadata.move_to_end(ticker)
        while len(self._ticker_metadata) > 512:
            self._ticker_metadata.popitem(last=False)

    def market_data_errors(self, ticker: Ticker) -> list[tuple[int, str]]:
        try:
            metadata = self._ticker_metadata.get(ticker)
        except TypeError:
            metadata = None
        if metadata is None:
            metadata = {}
        return list(metadata.get("errors", getattr(ticker, "_etrader_market_data_errors", [])))

    def ticker_side_receipt(self, ticker: Ticker, side: str) -> tuple[datetime | None, float | None]:
        if side not in ("bid", "ask"):
            raise ValueError("side must be bid or ask")
        try:
            metadata = self._ticker_metadata.get(ticker, {})
        except TypeError:
            metadata = {}
        return metadata.get(f"{side}_received_at"), metadata.get(f"{side}_received_price")

    async def qualify_contract(self, spec: InstrumentContractSpec) -> Contract:
        return await get_product_adapter(spec.instrument_type).qualify_contract(self, spec)
