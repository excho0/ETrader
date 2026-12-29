from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import re
from collections import Counter, deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from fractions import Fraction
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from ib_async import DeltaNeutralContract
from peewee import ModelSelect
from pydantic import BaseModel

from app.core.config import Settings
from app.core.contract_types import DISCOVERY_ONLY_SEC_TYPES
from app.core.error_privacy import connection_failure_category
from app.core.instrument_types import InstrumentType
from app.services.products.quote_values import generic_quote_values
from app.services.products.event_contracts import quote_context as event_contract_quote_context
from app.services.scoped_order_identity import missing_identity_fields, scoped_order_identity
from app.services.bounded_execution_collector import BoundedExecutions
from app.services.risk.broker_intake import compare_stock_observations
from app.services.risk.daily_ledger import DailyExposureLedger, LedgerError
from app.services.risk.replacement_observation import observe_replacement
from app.services.risk.fx_quote_observation import FxQuoteObservation, observe_fx_quote
from app.db import (
    ApprovalMandateStore,
    AuditEventRecord,
    IdempotencyRecord,
    OrderLifecycleRecord,
    PositionSnapshotRecord,
    SubmissionIntent,
    database,
    dump_json,
    initialize_database,
)
from app.core.errors import PreSendAccountObservationRejected, PreSendFxObservationRejected, PreSendQuoteRejected, TradingConnectionError, TradingValidationError
from app.models.health import PublicHealthResponse, ReadinessResponse
from app.models.trading import (
    AccountRiskSnapshotResponse,
    AccountPnLResponse,
    AccountSummaryResponse,
    AccountValue,
    ApprovalDecisionRequest,
    ApprovalMandateRequest,
    ApprovalMandateResponse,
    AuditBehaviorBreakdownItem,
    AuditBehaviorSummaryResponse,
    AuditEventResponse,
    CashSizingRequest,
    CashSizingResponse,
    CancelAllOrdersResponse,
    ClosePositionRequest,
    SubmissionBrokerObservation,
    ObservedSubmissionOrder,
    ObservedSubmissionFill,
    ConnectivityProbeResponse,
    ConnectivityProbeTargetResponse,
    ContractDiscoveryRequest,
    ContractDiscoveryResponse,
    ContractVenueMarketRuleRequest,
    ContractVenueMarketRuleResponse,
    StockSymbolSearchRequest,
    StockSymbolSearchResponse,
    StockSymbolMatch,
    GenericPortfolioItem,
    GenericPortfolioResponse,
    GenericOpenOrderItem,
    GenericOpenOrdersResponse,
    MarketRuleResponse,
    PriceIncrementItem,
    ContractComboLeg,
    ComboQuoteRequest,
    ComboQuoteResponse,
    ComboLegQuoteObservation,
    ComboFillRiskPreview,
    ComboFillScenario,
    ComboFillScenarioLeg,
    QualifiedComboQuoteLeg,
    ComboHistoryRequest,
    ComboHistoryResponse,
    ComboLegHistoryItem,
    ComboLegHistoryResponse,
    DeltaNeutralFields,
    SecurityIdentifier,
    BondContractDetails,
    DiscoveredContract,
    GenericContractQuoteRequest,
    GenericContractQuoteResponse,
    EventContractQuoteContext,
    MarketDepthVenue,
    MarketDepthVenuesResponse,
    GenericContractPnLRequest,
    GenericContractPnLResponse,
    OptionGreeks,
    OptionModelSensitivity,
    GenericHistoryRequest,
    GenericHistoryResponse,

    OptionChainRequest,
    OptionChainItem,
    OptionChainsResponse,
    ExecutionGuardrailsResponse,
    ExecutionReportResponse,
    BrokerExecutionObservation,
    BrokerExecutionDeltaNeutralObservation,
    BrokerExecutionLegObservation,
    BrokerExecutionSnapshot,
    BrokerLedgerComparisonResponse,
    DailyExposureReadResponse,
    PaperMarginPreviewRequest,
    PaperMarginPreviewResponse,
    ExecutionQualityResponse,
    HistoricalBarResponse,
    HistoricalBarsResponse,
    HistoricalNewsRequest,
    HistoricalNewsResponse,
    InstrumentContractSpec,
    LevelMapResponse,
    MarketQuoteResponse,
    MarketSnapshotResponse,
    MarketSessionStatusResponse,
    MultiTimeframeBarsResponse,
    NewsArticleResponse,
    NewsProvidersResponse,
    OpenOrderResponse,
    OpenPositionRequest,
    OrderAdvisorResponse,
    OrderCancellationResponse,
    OrderLifecycleEventResponse,
    OrderStatusResponse,
    OrderPreviewRequest,
    OrderPreviewResponse,
    OrderReplaceRequest,
    ReplacementObservation,
    OrderSubmissionResponse,
    PolicyProfileResponse,
    PortfolioRiskItem,
    PortfolioRiskSnapshotResponse,
    PendingOrderFxQuoteEvidence,
    PnLSubscriptionItem,
    PnLSubscriptionsResponse,
    CancelPnLSubscriptionRequest,
    CancelPnLSubscriptionResponse,
    PositionExitOcaRequest,
    OcaPairApprovalRequest,
    OcaPairApprovalScope,
    OcaPairRiskPreviewResponse,
    PositionSnapshotResponse,
    PositionActionPlanResponse,
    PositionResponse,
    SymbolPnLResponse,
    QualifiedContractResponse,
    QualifiedStockContractResponse,
    ReducePositionRequest,
    BrokerReconciliationResponse,
    SupportedInstrumentTypesResponse,
    SymbolConflictResponse,
    SymbolExposureResponse,
    TradeCandidateEvaluationResponse,
)
from app.services.news.registry import get_news_adapter
from app.services import execution_guard, submission_journal
from app.services.risk import account_value_execution_gate
from app.services.paper_ack import PaperAcknowledgements
from app.services.products.registry import list_supported_instrument_types
if TYPE_CHECKING:
    from ib_async import AccountValue as BrokerAccountValue
    from ib_async import ContractDetails
    from ib_async import Position as BrokerPosition
    from ib_async import Trade



@dataclass
class PolicyProfile:
    name: str
    max_trade_notional: float
    max_position_notional: float
    max_symbol_concentration_pct: float
    max_daily_new_exposure: float
    max_open_orders_per_symbol: int
    block_delayed_market_orders: bool
    max_market_spread_bps: float
    require_limit_for_wide_spread: bool
    wide_spread_bps: float
    require_approval_for_all: bool
    approval_trade_notional: float


@dataclass
class ApprovalMandate:
    mandate_id: str
    status: str
    created_at: datetime
    expires_at: datetime
    instrument_type: InstrumentType
    target_mode: str
    symbols: list[str]
    actions: list[str]
    max_order_notional: float
    max_uses: int
    uses_consumed: int
    note: str | None = None
    requester: str | None = None
    approved_by: str | None = None
    request: OrderPreviewRequest | None = None
    policy_decision: str | None = None
    approval_required: bool | None = None
    guardrails: ExecutionGuardrailsResponse | None = None
    request_context: dict[str, object] = field(default_factory=dict)


@dataclass
class TradingRuntime:
    approval_mandates: dict[str, ApprovalMandate] = field(default_factory=dict)
    recent_policy_blocks: deque[str] = field(default_factory=lambda: deque(maxlen=20))
    reconnect_state: str | None = None
    last_broker_sync_at: datetime | None = None
    approval_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    idempotency_records: dict[str, OrderSubmissionResponse] = field(default_factory=dict)
    pending_request_ids: set[str] = field(default_factory=set)
    idempotency_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    execution_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    audit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_database_mode: Literal["paper", "live"] | None = None
    active_database_path: str | None = None


@dataclass
class ReadCacheEntry:
    value: Any
    expires_at: datetime


_RUNTIME = TradingRuntime()


def _model_payload(model: BaseModel) -> dict[str, object]:
    return model.model_dump(mode="json")


def _json_object(raw: str | None) -> dict[str, object]:
    if not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except Exception:
        return {}
    return decoded if isinstance(decoded, dict) else {}


class _NullIBGatewayClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.ib = object()
        self.connected_mode: Literal["paper", "live"] | None = None
        self.connected_host: str | None = None
        self.connected_port: int | None = None

    def connection_candidates(self) -> list[dict[str, object]]:
        port = (self._settings.ib_gateway_live_port if self._settings.resolved_database_mode() == "live"
                else self._settings.ib_gateway_paper_port)
        return [{"host": self._settings.ib_gateway_host, "port": port}]

    def is_connected(self) -> bool:
        return False

    async def ensure_connected(self) -> None:
        return None

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        self.connected_mode = None
        self.connected_port = None

    async def probe_socket(self, *, host: str | None = None, port: int | None = None) -> None:
        return None

    async def managed_accounts(self) -> list[str]:
        return []

    async def market_rule(self, market_rule_id: int):
        raise TradingConnectionError("IB client is not available in test mode")

    async def combo_contract_history(self, query: ComboHistoryRequest):
        raise TradingConnectionError("IB client is not available in test mode")

    async def discover_contracts(self, query: ContractDiscoveryRequest):
        raise TradingConnectionError("IB client is not available in test mode")

    async def account_pnl(self, *, account: str, model_code: str = ""):
        raise TradingConnectionError("IB client is not available in test mode")

    async def symbol_pnl_single(self, *, account: str, model_code: str, con_id: int):
        raise TradingConnectionError("IB client is not available in test mode")

    async def pnl_subscriptions(self):
        return [], []

    async def news_providers(self):
        raise TradingConnectionError("IB client is not available in test mode")

    async def historical_news(
        self,
        *,
        con_id: int,
        provider_codes: list[str],
        start_date_time: str,
        end_date_time: str,
        total_results: int,
    ):
        raise TradingConnectionError("IB client is not available in test mode")

    async def news_article(self, *, provider_code: str, article_id: str):
        raise TradingConnectionError("IB client is not available in test mode")


class TradingService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        if settings.env == "test":
            self._client = _NullIBGatewayClient(settings)
        else:
            from app.services.ib_client import IBGatewayClient

            self._client = IBGatewayClient(settings)
        self._request_lock = asyncio.Lock()
        self._logger = logging.getLogger("uvicorn.app.trading")
        self._audit_logger = logging.getLogger("uvicorn.app.audit")
        self._reconnect_task: asyncio.Task[None] | None = None
        self._shutdown_event = asyncio.Event()
        self._runtime = _RUNTIME
        self._read_cache: dict[str, ReadCacheEntry] = {}
        self._read_inflight: dict[str, asyncio.Task[Any]] = {}
        self._read_cache_lock = asyncio.Lock()

    @classmethod
    def _market_rule_response(cls, market_rule_id: int, observation) -> MarketRuleResponse:
        values = []
        edges = set()
        for item in observation.increments or []:
            edge = cls._normalize_optional_float(item.lowEdge)
            increment = cls._normalize_optional_float(item.increment)
            if edge is None or increment is None or increment <= 0 or edge in edges:
                raise TradingValidationError("Broker returned an invalid market rule increment")
            edges.add(edge)
            values.append(PriceIncrementItem(low_edge=edge, increment=increment))
        return MarketRuleResponse(market_rule_id=market_rule_id, available=bool(values),
                                  increments=sorted(values, key=lambda item: item.low_edge),
                                  observed_at=observation.observed_at, from_cache=observation.from_cache)

    async def get_market_rule(self, market_rule_id: int) -> MarketRuleResponse:
        if type(market_rule_id) is not int or not 0 < market_rule_id < 2147483647:
            raise TradingValidationError("Market rule ID must be a positive broker ID")
        async with self._request_lock:
            observation = await self._client.market_rule(market_rule_id)
        return self._market_rule_response(market_rule_id, observation)

    async def resolve_contract_venue_market_rule(self, query: ContractVenueMarketRuleRequest) -> ContractVenueMarketRuleResponse:
        """Resolve a venue-aligned rule in one session; this never validates an order."""
        async with self._request_lock:
            await self._client.ensure_connected()
            generation = self._client._session_generation
            if type(generation) is not int or generation <= 0:
                raise TradingValidationError("A valid broker session is required for market-rule resolution")
            broker = self._client.ib

            def check_session():
                if (not self._client.is_connected() or self._client._session_generation != generation
                        or self._client.ib is not broker):
                    raise TradingValidationError("Broker session changed during contract market-rule resolution")

            check_session()
            details = await self._client.discover_contracts(
                ContractDiscoveryRequest(con_id=query.con_id, exchange=query.exchange))
            check_session()
            if len(details) != 1 or getattr(details[0], "contract", None) is None:
                raise TradingValidationError("Market-rule resolution requires exactly one broker contract")
            detail = details[0]
            contract = detail.contract
            if (type(getattr(contract, "conId", None)) is not int or contract.conId != query.con_id
                    or not isinstance(getattr(contract, "secType", None), str) or not contract.secType.strip()):
                raise TradingValidationError("Broker contract identity does not match the request")
            if contract.secType.strip().upper() == "BAG":
                raise TradingValidationError("Combination contract market-rule resolution requires explicit leg identity")
            response = dict(con_id=query.con_id, sec_type=contract.secType, symbol=contract.symbol or "",
                            currency=contract.currency or "", exchange=query.exchange, reference_price=query.reference_price,
                            reference_quantity=query.reference_quantity,
                            band_selection="unavailable" if query.reference_price is not None else "not_requested")
            for output, attribute in (("min_size", "minSize"), ("size_increment", "sizeIncrement")):
                raw = getattr(detail, attribute, None)
                if type(raw) not in (int, float, Decimal, str) or len(str(raw)) > 128:
                    continue
                try:
                    value = Decimal(str(raw))
                    if value.is_finite() and 0 < value < Decimal("1e100"):
                        response[output] = value
                except (InvalidOperation, ValueError):
                    pass
            if query.reference_quantity is not None and response.get("min_size") is not None:
                response["quantity_meets_minimum"] = query.reference_quantity >= response["min_size"]
                if response.get("size_increment") is not None:
                    from app.services.risk.price_grid import price_on_observed_grid
                    # Minimum size is a lower bound, not a documented grid origin.
                    # Only infer alignment when the minimum itself is a multiple
                    # of the increment from zero.
                    increment = response["size_increment"]
                    minimum = response["min_size"]
                    if (query.reference_quantity >= minimum
                            and price_on_observed_grid(minimum, Decimal(0), increment) is True):
                        response["reference_quantity_on_grid"] = price_on_observed_grid(
                            query.reference_quantity, Decimal(0), increment)
            exchanges_raw = getattr(detail, "validExchanges", None) or ""
            rules_raw = getattr(detail, "marketRuleIds", None) or ""
            if not isinstance(exchanges_raw, str) or not isinstance(rules_raw, str):
                raise TradingValidationError("Broker exchange-to-rule mapping is invalid")
            if not exchanges_raw and not rules_raw:
                return ContractVenueMarketRuleResponse(**response, status="rule_unavailable")
            venues = [part.strip().upper() for part in exchanges_raw.split(",")]
            rules = [part.strip() for part in rules_raw.split(",")]
            if (len(venues) != len(rules) or len(venues) > 512
                    or any(not venue or not venue.isascii() or not venue.isprintable()
                           or any(char.isspace() for char in venue) for venue in venues)
                    or len(set(venues)) != len(venues)):
                raise TradingValidationError("Broker exchange-to-rule mapping is ambiguous")
            if query.exchange not in venues:
                return ContractVenueMarketRuleResponse(**response, status="venue_unavailable")
            raw_id = rules[venues.index(query.exchange)]
            if not raw_id:
                return ContractVenueMarketRuleResponse(**response, status="rule_unavailable")
            if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 10 or not 0 < int(raw_id) < 2147483647:
                raise TradingValidationError("Broker market-rule ID is invalid")
            rule_id = int(raw_id)
            observation = await self._client.market_rule(rule_id)
            check_session()
            resolved = self._market_rule_response(rule_id, observation)
            if query.reference_price is not None and resolved.available:
                eligible = [band for band in resolved.increments
                            if Decimal(str(band.low_edge)) <= query.reference_price]
                if eligible:
                    from app.services.risk.price_grid import price_on_observed_grid
                    band = eligible[-1]
                    response.update(band_selection="selected", selected_band=band,
                                    reference_price_on_grid=price_on_observed_grid(
                                        query.reference_price, band.low_edge, band.increment))
                else:
                    response.update(band_selection="below_first_band")
            return ContractVenueMarketRuleResponse(**response, market_rule_id=rule_id,
                status="available" if resolved.available else "bands_unavailable", increments=resolved.increments,
                observed_at=resolved.observed_at, from_cache=resolved.from_cache)

    async def discover_contracts(self, query: ContractDiscoveryRequest) -> ContractDiscoveryResponse:
        async with self._request_lock:
            details = await self._client.discover_contracts(query)
        results: list[DiscoveredContract] = []
        for item in details[:query.limit]:
            contract = item.contract
            if contract is None:
                continue
            warnings: list[str] = []
            neutral = None
            raw_neutral = contract.deltaNeutralContract
            if raw_neutral is not None:
                try:
                    neutral = DeltaNeutralFields(con_id=raw_neutral.conId, delta=raw_neutral.delta, price=raw_neutral.price)
                except (AttributeError, TypeError, ValueError):
                    warnings.append("Broker returned incomplete or invalid delta-neutral metadata.")
            identifiers = []
            for identifier in item.secIdList or []:
                tag, value = getattr(identifier, "tag", None), getattr(identifier, "value", None)
                if isinstance(tag, str) and tag and isinstance(value, str) and value:
                    identifiers.append(SecurityIdentifier(type=tag, value=value))
                else:
                    warnings.append("Broker returned an incomplete security identifier.")
            bond = None
            if contract.secType.upper() == "BOND":
                coupon = self._normalize_optional_float(item.coupon)
                bond = BondContractDetails(
                    cusip=item.cusip or None, ratings=item.ratings or None,
                    description_appendix=item.descAppend or None, bond_type=item.bondType or None,
                    coupon_type=item.couponType or None, coupon=coupon if coupon not in (None, 0) else None,
                    maturity=item.maturity or None, issue_date=item.issueDate or None,
                    callable_reported=True if item.callable else None, putable_reported=True if item.putable else None,
                    convertible_reported=True if item.convertible else None, next_option_date=item.nextOptionDate or None,
                    next_option_type=item.nextOptionType or None,
                    next_option_partial_reported=True if item.nextOptionPartial else None, notes=item.notes or None,
                )
            # IB defines these as parallel lists. Never zip mismatched lists:
            # doing so could silently associate a rule with the wrong venue.
            venues = [v.strip() for v in (item.validExchanges or "").split(",")]
            rules = [v.strip() for v in (item.marketRuleIds or "").split(",")]
            venue_rules = []
            venue_warning = None
            if not item.validExchanges and not item.marketRuleIds:
                venue_warning = "Broker did not provide exchange-to-market-rule mapping."
            elif (len(venues) != len(rules) or any(not v for v in venues)
                  or len({v.upper() for v in venues}) != len(venues)):
                venue_warning = "Broker returned an ambiguous exchange-to-market-rule mapping."
            else:
                for venue, rule in zip(venues, rules, strict=True):
                    rule_id = int(rule) if rule.isascii() and rule.isdecimal() and len(rule) <= 10 else 0
                    if not 0 < rule_id < 2147483647:
                        rule_id = None
                        venue_warning = "Some venues have no usable broker market rule ID."
                    venue_rules.append({"exchange": venue, "market_rule_id": rule_id})
            results.append(DiscoveredContract(
                con_id=contract.conId, sec_type=contract.secType, symbol=contract.symbol,
                exchange=contract.exchange, primary_exchange=contract.primaryExchange,
                currency=contract.currency, local_symbol=contract.localSymbol,
                trading_class=contract.tradingClass, expiry=contract.lastTradeDateOrContractMonth,
                last_trade_date=contract.lastTradeDate,
                strike=contract.strike, right=contract.right, multiplier=contract.multiplier,
                sec_id_type=contract.secIdType or "", sec_id=contract.secId or "",
                description=contract.description or "", issuer_id=contract.issuerId or "",
                combo_legs_description=contract.comboLegsDescrip or "", delta_neutral=neutral,
                combo_legs=[ContractComboLeg(con_id=leg.conId, ratio=leg.ratio, action=leg.action,
                    exchange=leg.exchange, open_close=leg.openClose, short_sale_slot=leg.shortSaleSlot,
                    designated_location=leg.designatedLocation, exempt_code=leg.exemptCode)
                    for leg in contract.comboLegs],
                long_name=item.longName, min_tick=self._normalize_optional_float(item.minTick),
                min_size=self._normalize_optional_float(item.minSize),
                size_increment=self._normalize_optional_float(item.sizeIncrement),
                order_types=item.orderTypes, valid_exchanges=item.validExchanges,
                market_rule_ids=item.marketRuleIds, venue_market_rules=venue_rules,
                venue_rule_warning=venue_warning, time_zone=item.timeZoneId,
                trading_hours=item.tradingHours, liquid_hours=item.liquidHours,
                underlying_con_id=item.underConId,
                underlying_symbol=item.underSymbol, underlying_sec_type=item.underSecType,
                contract_month=item.contractMonth, real_expiration_date=item.realExpirationDate,
                last_trade_time=item.lastTradeTime, market_name=item.marketName, stock_type=item.stockType,
                industry=item.industry, category=item.category, subcategory=item.subcategory,
                md_size_multiplier=(item.mdSizeMultiplier if type(getattr(item, "mdSizeMultiplier", None)) is int
                                    and 0 < item.mdSizeMultiplier < 2147483647 else None),
                agg_group=(item.aggGroup if type(item.aggGroup) is int
                           and 0 <= item.aggGroup < 2147483647 else None),
                price_magnifier=item.priceMagnifier if isinstance(item.priceMagnifier, int) and 0 < item.priceMagnifier < 2147483647 else None,
                suggested_size_increment=(value if (value := self._normalize_optional_float(item.suggestedSizeIncrement)) is not None and value > 0 else None),
                economic_value_rule=item.evRule,
                economic_value_multiplier=self._normalize_optional_float(item.evMultiplier) or None,
                min_algo_size=self._normalize_optional_float(item.minAlgoSize),
                last_price_precision=(item.lastPricePrecision if type(item.lastPricePrecision) is int
                                      and 0 <= item.lastPricePrecision <= 18 else None),
                last_size_precision=(item.lastSizePrecision if type(item.lastSizePrecision) is int
                                     and 0 <= item.lastSizePrecision <= 18 else None),
                security_identifiers=identifiers, bond=bond, metadata_warnings=warnings,
                fund_name=item.fundName, fund_family=item.fundFamily, fund_type=item.fundType,
                fund_front_load=item.fundFrontLoad, fund_back_load=item.fundBackLoad,
                fund_back_load_time_interval=item.fundBackLoadTimeInterval,
                fund_management_fee=item.fundManagementFee, fund_closed=bool(item.fundClosed),
                fund_closed_for_new_investors=bool(item.fundClosedForNewInvestors),
                fund_closed_for_new_money=bool(item.fundClosedForNewMoney),
                fund_notify_amount=item.fundNotifyAmount,
                fund_minimum_initial_purchase=item.fundMinimumInitialPurchase,
                fund_subsequent_minimum_purchase=item.fundSubsequentMinimumPurchase,
                fund_blue_sky_states=item.fundBlueSkyStates,
                fund_blue_sky_territories=item.fundBlueSkyTerritories,
                fund_distribution_policy_indicator=item.fundDistributionPolicyIndicator,
                fund_asset_type=item.fundAssetType,
                ineligibility_reasons=[str(reason) for reason in (item.ineligibilityReasonList or [])
                                       if isinstance(reason, str)],
                event_contract_id=item.eventContract1,
                event_contract_description=item.eventContractDescription1,
                event_contract_description_secondary=item.eventContractDescription2,
                settlement_method=item.settlementMethod,
                include_expired=bool(contract.includeExpired),
            ))
        return ContractDiscoveryResponse(results=results, returned_count=len(results),
                                         total_matches=len(details), truncated=len(details) > query.limit)

    async def paper_margin_preview(self, query: PaperMarginPreviewRequest) -> PaperMarginPreviewResponse:
        try:
            async with self._request_lock:
                contract, state = await self._client.paper_margin_preview(query)
        except asyncio.TimeoutError as exc:
            raise TradingConnectionError("Paper margin preview timed out; reconnect before retrying") from exc
        def amount(value: object, *, nonnegative: bool = False) -> str | None:
            try:
                number = Decimal(str(value))
                if not number.is_finite() or number.copy_abs() >= Decimal("1e100") or (nonnegative and number < 0):
                    return None
                return str(number)
            except (InvalidOperation, ValueError, TypeError):
                return None
        warning = str(getattr(state, "warningText", "") or "")
        return PaperMarginPreviewResponse(
            account=query.account, con_id=contract.conId, security_type=contract.secType, exchange=contract.exchange,
            initial_margin_change=amount(getattr(state, "initMarginChange", None)),
            maintenance_margin_change=amount(getattr(state, "maintMarginChange", None)),
            equity_with_loan_change=amount(getattr(state, "equityWithLoanChange", None)),
            commission=amount(getattr(state, "commissionAndFees", None), nonnegative=True),
            commission_currency=str(getattr(state, "commissionCurrency", "") or "") or None,
            warning=warning[:2048] or None, warning_truncated=len(warning) > 2048)

    async def get_market_depth_venues(self, limit: int = 100) -> MarketDepthVenuesResponse:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise TradingValidationError("Venue limit must be between 1 and 500")
        async with self._request_lock:
            rows = await self._client.market_depth_venues()
        return MarketDepthVenuesResponse(
            venues=[MarketDepthVenue(exchange=row.exchange, sec_type=row.secType,
                listing_exchange=row.listingExch, service_data_type=row.serviceDataType,
                aggregation_group=row.aggGroup) for row in rows[:limit]],
            total_returned_by_broker=len(rows), truncated=len(rows) > limit,
        )

    async def search_stock_symbols(self, query: StockSymbolSearchRequest) -> StockSymbolSearchResponse:
        async with self._request_lock:
            descriptions = await self._client.search_stock_symbols(query.pattern)
        matches = []
        for item in descriptions[:query.limit]:
            contract = item.contract
            if contract is None:
                raise TradingConnectionError("Broker symbol search returned an incomplete contract")
            matches.append(StockSymbolMatch(
                con_id=contract.conId, symbol=contract.symbol, sec_type=contract.secType,
                primary_exchange=contract.primaryExchange, currency=contract.currency,
                description=contract.description, issuer_id=contract.issuerId,
                derivative_sec_types=list(item.derivativeSecTypes or []),
            ))
        return StockSymbolSearchResponse(
            pattern=query.pattern, matches=matches, broker_returned_count=len(descriptions),
            truncated_by_limit=len(descriptions) > len(matches), broker_may_have_more=True,
        )

    async def get_combo_history(self, query: ComboHistoryRequest) -> ComboHistoryResponse:
        try:
            async with self._request_lock:
                contract, bars = await self._client.combo_contract_history(query)
        except ValueError as exc:
            message = str(exc) if str(exc).startswith("Unable to load historical bars:") else ""
            broker_error_codes = sorted({int(code) for code in re.findall(r"\bcode (\d{1,6})\b", message)})
            leg_history = await self.get_combo_leg_history(query)
            return ComboHistoryResponse(
                symbol=query.symbol.upper(), currency=query.currency.upper(), exchange=query.exchange.upper(),
                legs=[leg.model_copy(update={"exchange": leg.exchange.upper()}) for leg in query.legs],
                timeframe=query.timeframe, duration=query.duration, what_to_show=query.what_to_show.upper(),
                use_rth=query.use_rth, total_bars=0, truncated=False, bars=[],
                representation="independent_leg_histories", leg_history=leg_history,
                broker_combo_error_codes=broker_error_codes,
                notice=("IBKR did not return broker combination bars. Independent leg histories are provided when available; "
                        "they are not synchronized, combined, or an execution quote."),
            )
        selected = bars[-query.max_bars:]
        return ComboHistoryResponse(
            symbol=contract.symbol, currency=contract.currency, exchange=contract.exchange,
            legs=[leg.model_copy(update={"exchange": leg.exchange.upper()}) for leg in query.legs],
            timeframe=query.timeframe, duration=query.duration, what_to_show=query.what_to_show.upper(),
            use_rth=query.use_rth, total_bars=len(bars), truncated=len(bars) > len(selected),
            bars=[self._normalize_historical_bar(bar) for bar in selected],
        )

    async def get_generic_contract_quote(self, query: GenericContractQuoteRequest) -> GenericContractQuoteResponse:
        try:
            async with self._request_lock:
                contract, contract_details, ticker, data_mode = await self._client.generic_contract_quote(
                    con_id=query.con_id, exchange=query.exchange)
        except ValueError as exc:
            raise TradingValidationError(str(exc)) from exc
        def greeks(value: object) -> OptionGreeks | None:
            if value is None:
                return None
            def field(name: str, sentinel: int) -> float | None:
                number = self._normalize_optional_float(getattr(value, name, None))
                return None if number == sentinel else number
            return OptionGreeks(
                implied_volatility=field("impliedVol", -1), delta=field("delta", -2),
                gamma=field("gamma", -2), vega=field("vega", -2), theta=field("theta", -2),
                option_price=field("optPrice", -1), underlying_price=field("undPrice", -1),
                present_value_dividends=field("pvDividend", -1),
            )
        values = generic_quote_values(ticker)
        bid, bid_size, ask, ask_size, last, last_size, close = (
            values[field] for field in ("bid", "bid_size", "ask", "ask_size", "last", "last_size", "close")
        )
        quote_time = getattr(ticker, "time", None)
        model_greeks = greeks(getattr(ticker, "modelGreeks", None))
        sensitivity = None
        if contract.secType in {"OPT", "FOP"} and data_mode in {"live", "delayed"} and contract.currency:
            try:
                multiplier = float(contract.multiplier)
            except (TypeError, ValueError, OverflowError):
                multiplier = float("nan")
            delta = model_greeks.delta if model_greeks is not None else None
            if (math.isfinite(multiplier) and 0 < multiplier <= 1e9 and delta is not None
                    and math.isfinite(delta) and -1 <= delta <= 1):
                sensitivity = OptionModelSensitivity(
                    multiplier=multiplier, model_delta=delta, quote_currency=contract.currency,
                    premium_change_per_underlying_unit_for_one_long_contract=delta * multiplier,
                )
        return GenericContractQuoteResponse(
            con_id=contract.conId, sec_type=contract.secType, symbol=contract.symbol,
            currency=contract.currency, exchange=contract.exchange, data_mode=data_mode,
            bid=bid, bid_size=bid_size, ask=ask, ask_size=ask_size,
            last=last, last_size=last_size, close=close,
            quote_time=quote_time.isoformat() if isinstance(quote_time, datetime) else None,
            model_greeks=model_greeks, model_sensitivity=sensitivity,
            event_contract=event_contract_quote_context(contract, contract_details),
            bid_greeks=greeks(getattr(ticker, "bidGreeks", None)),
            ask_greeks=greeks(getattr(ticker, "askGreeks", None)),
            last_greeks=greeks(getattr(ticker, "lastGreeks", None)),
            quote_available=any(value is not None for value in (bid, ask, last, close)),
            has_two_sided_market=bid is not None and ask is not None,
        )

    async def get_combo_quote(self, query: ComboQuoteRequest) -> ComboQuoteResponse:
        async with self._request_lock:
            contract, ticker, data_mode, note, resolved_legs, raw_leg_quotes = await self._client.combo_contract_quote(query)

        def side(price: object, size: object) -> tuple[float | None, float | None]:
            price_value = self._normalize_optional_float(price)
            size_value = self._normalize_optional_float(size)
            if isinstance(price, bool) or isinstance(size, bool) or price_value is None or size_value is None or size_value <= 0:
                return None, None
            return price_value, size_value

        bid, bid_size = side(ticker.bid, ticker.bidSize)
        ask, ask_size = side(ticker.ask, ticker.askSize)
        quote_time = getattr(ticker, "time", None)
        legs = []
        for requested, resolved in zip(query.legs, resolved_legs, strict=True):
            legs.append(QualifiedComboQuoteLeg(
                **requested.model_dump(),
                sec_type=resolved.secType,
                symbol=resolved.symbol,
                currency=resolved.currency,
                local_symbol=resolved.localSymbol,
                trading_class=resolved.tradingClass,
                expiry=resolved.lastTradeDateOrContractMonth,
                strike=resolved.strike,
                right=resolved.right,
                multiplier=resolved.multiplier,
            ))
        leg_quotes = []
        for requested, (leg_ticker, leg_mode, leg_note) in zip(query.legs, raw_leg_quotes, strict=bool(raw_leg_quotes)):
            leg_bid, leg_bid_size = side(leg_ticker.bid, leg_ticker.bidSize)
            leg_ask, leg_ask_size = side(leg_ticker.ask, leg_ticker.askSize)
            leg_time = getattr(leg_ticker, "time", None)
            leg_quotes.append(ComboLegQuoteObservation(
                con_id=requested.con_id, exchange=requested.exchange.upper(), data_mode=leg_mode,
                bid=leg_bid, bid_size=leg_bid_size, ask=leg_ask, ask_size=leg_ask_size,
                quote_time=leg_time.isoformat() if isinstance(leg_time, datetime) else None,
                quote_available=leg_bid is not None or leg_ask is not None,
                availability_note=leg_note,
            ))
        fill_risk_preview = None
        if query.preview_action is not None and query.preview_quantity is not None:
            signed_quantities: list[float] = []
            for requested in query.legs:
                direction = 1.0 if requested.action == query.preview_action else -1.0
                signed_quantity = query.preview_quantity * requested.ratio * direction
                if not math.isfinite(signed_quantity):
                    raise TradingValidationError("Combo fill preview quantity exceeds the supported numeric range")
                signed_quantities.append(signed_quantity)

            def scenario_leg(index: int, *, filled_indices: set[int]) -> ComboFillScenarioLeg:
                requested, resolved = query.legs[index], resolved_legs[index]
                return ComboFillScenarioLeg(
                    con_id=requested.con_id,
                    sec_type=str(resolved.secType or "").upper(),
                    currency=str(resolved.currency or "").upper(),
                    ratio=requested.ratio,
                    combo_leg_action=requested.action,
                    signed_quantity=signed_quantities[index] if index in filled_indices else 0.0,
                )

            def estimate_legged_price(filled_indices: set[int]) -> tuple[float | None, str | None, float | None]:
                """Estimate a legged top-of-book combo price only from compatible live sized quotes."""
                if len(leg_quotes) != len(query.legs) or not filled_indices:
                    return None, None, None
                combo_currency = str(contract.currency or "").strip().upper()
                if not combo_currency:
                    return None, None, None
                try:
                    multipliers = [Decimal(leg.multiplier) for leg in legs]
                except (InvalidOperation, TypeError, ValueError):
                    return None, None, None
                if (len(multipliers) != len(query.legs)
                        or any(not multiplier.is_finite() or multiplier <= 0 for multiplier in multipliers)
                        or any(multiplier != multipliers[0] for multiplier in multipliers[1:])
                        or any(leg.currency.strip().upper() != combo_currency for leg in legs)):
                    return None, None, None
                signed_prices: list[Decimal] = []
                try:
                    for index in sorted(filled_indices):
                        quote = leg_quotes[index]
                        if quote.data_mode != "live":
                            return None, None, None
                        if (quote.bid is None or quote.ask is None or quote.bid_size is None
                                or quote.ask_size is None or quote.bid > quote.ask):
                            return None, None, None
                        signed_quantity = signed_quantities[index]
                        if signed_quantity > 0:
                            if quote.ask_size < signed_quantity:
                                return None, None, None
                            price = Decimal(str(quote.ask))
                        else:
                            if quote.bid_size < abs(signed_quantity):
                                return None, None, None
                            price = Decimal(str(quote.bid))
                        if not price.is_finite():
                            return None, None, None
                        ratio_sign = Decimal(1) if signed_quantity > 0 else Decimal(-1)
                        ratio = Decimal(query.legs[index].ratio) * ratio_sign
                        signed_prices.append(ratio * price)
                except (InvalidOperation, TypeError, ValueError, ZeroDivisionError):
                    return None, None, None
                combo_sign = Decimal(1) if query.preview_action == "BUY" else Decimal(-1)
                estimated_price = combo_sign * sum(signed_prices, Decimal(0))
                try:
                    numeric_price = float(estimated_price)
                    numeric_multiplier = float(multipliers[0])
                except (OverflowError, ValueError):
                    return None, None, None
                if not math.isfinite(numeric_price) or not math.isfinite(numeric_multiplier):
                    return None, None, None
                return numeric_price, combo_currency, numeric_multiplier

            scenarios = []
            leg_count = len(query.legs)
            for mask in [((1 << leg_count) - 1), *range(1, (1 << leg_count) - 1)]:
                filled_indices = {index for index in range(leg_count) if mask & (1 << index)}
                if len(filled_indices) == leg_count:
                    scenario = "all_legs_fill"
                elif len(filled_indices) == 1:
                    scenario = "one_leg_fills_alone"
                else:
                    scenario = "multiple_legs_fill_subset"
                filled_leg_con_ids = [query.legs[index].con_id for index in range(leg_count)
                                      if index in filled_indices]
                estimated_price, estimated_currency, estimated_multiplier = estimate_legged_price(filled_indices)
                scenarios.append(ComboFillScenario(
                    scenario=scenario,
                    isolated_leg_con_id=filled_leg_con_ids[0] if len(filled_leg_con_ids) == 1 else None,
                    filled_leg_con_ids=filled_leg_con_ids,
                    legs=[scenario_leg(index, filled_indices=filled_indices) for index in range(leg_count)],
                    estimated_net_price=estimated_price,
                    estimated_price_currency=estimated_currency,
                    estimated_common_multiplier=estimated_multiplier,
                ))
            fill_risk_preview = ComboFillRiskPreview(
                combo_action=query.preview_action,
                combo_quantity=query.preview_quantity,
                scenarios=scenarios,
            )
        return ComboQuoteResponse(
            symbol=contract.symbol, currency=contract.currency, exchange=contract.exchange,
            legs=legs,
            data_mode=data_mode, bid=bid, bid_size=bid_size, ask=ask, ask_size=ask_size,
            quote_time=quote_time.isoformat() if isinstance(quote_time, datetime) else None,
            quote_available=bid is not None or ask is not None, availability_note=note,
            representation="broker_combo" if not raw_leg_quotes else "independent_leg_quotes",
            leg_quotes=leg_quotes,
            fill_risk_preview=fill_risk_preview,
            notice=("Independent per-leg broker observations only; no combo price is derived, and quote "
                    "freshness, leg entitlements, execution or risk support are not established."
                    if raw_leg_quotes else
                    "Broker-reported combination quote for broker-qualified legs; quote freshness, "
                    "leg entitlements and execution or risk support are not established."),
        )

    async def get_combo_leg_history(self, query: ComboHistoryRequest) -> ComboLegHistoryResponse:
        results: list[ComboLegHistoryItem] = []
        async with self._request_lock:
            await self._client.ensure_connected()
            generation = self._client._session_generation
            session_consistent = self._client.is_connected()
            for leg in query.legs:
                normalized_leg = leg.model_copy(update={"exchange": leg.exchange.upper()})
                if not session_consistent:
                    results.append(ComboLegHistoryItem(leg=normalized_leg, error="Broker session changed; request not attempted"))
                    continue
                try:
                    details = await self._client.discover_contracts(ContractDiscoveryRequest(con_id=leg.con_id, exchange=leg.exchange))
                    matches = [item.contract for item in details if item.contract is not None and item.contract.conId == leg.con_id]
                    if len(matches) != 1 or matches[0].secType in {"BAG", "CONTFUT", *DISCOVERY_ONLY_SEC_TYPES}:
                        raise ValueError("Leg did not resolve to exactly one supported individual contract")
                    contract = matches[0]
                except Exception:
                    results.append(ComboLegHistoryItem(leg=normalized_leg, error="Leg qualification failed or was ambiguous"))
                else:
                    if not self._client.is_connected() or self._client._session_generation != generation:
                        session_consistent = False
                        results.append(ComboLegHistoryItem(leg=normalized_leg, error="Broker session changed during qualification"))
                        continue
                    try:
                        bars = await self._client.request_historical_bars(
                            contract, symbol=contract.symbol, timeframe=query.timeframe, duration=query.duration,
                            what_to_show=query.what_to_show.upper(), use_rth=query.use_rth,
                        )
                        if not bars:
                            raise ValueError("Unable to load historical bars: broker returned no historical bars")
                        selected = bars[-query.max_bars:]
                        item = ComboLegHistoryItem(leg=normalized_leg, sec_type=contract.secType,
                            symbol=contract.symbol, currency=contract.currency, total_bars=len(bars),
                            truncated=len(bars) > len(selected), bars=[self._normalize_historical_bar(bar) for bar in selected])
                    except Exception as exc:
                        # Only codes from our sanitized history error are exposed, never raw broker text.
                        message = str(exc) if isinstance(exc, ValueError) and str(exc).startswith("Unable to load historical bars:") else ""
                        codes = sorted({int(code) for code in re.findall(r"\bcode (\d{1,6})\b", message)})
                        item = ComboLegHistoryItem(leg=normalized_leg, sec_type=contract.secType,
                            symbol=contract.symbol, currency=contract.currency,
                            error="Historical data unavailable for this leg", broker_error_codes=codes)
                    results.append(item)
                if not self._client.is_connected() or self._client._session_generation != generation:
                    session_consistent = False
            if not session_consistent:
                # A reconnect invalidates the combined observation, even if some requests succeeded.
                for item in results:
                    item.bars = []
                    item.total_bars = 0
                    item.truncated = False
                    item.error = "Broker session changed; retry the entire request"
        return ComboLegHistoryResponse(
            symbol=query.symbol.upper(), currency=query.currency.upper(), exchange=query.exchange.upper(),
            timeframe=query.timeframe, duration=query.duration, what_to_show=query.what_to_show.upper(),
            use_rth=query.use_rth, complete=session_consistent and all(item.error is None and item.total_bars > 0 for item in results),
            session_consistent=session_consistent, legs=results,
        )

    async def get_generic_history(self, query: GenericHistoryRequest) -> GenericHistoryResponse:
        try:
            async with self._request_lock:
                contract, bars = await self._client.generic_contract_history(query)
        except ValueError as exc:
            raise TradingValidationError(str(exc)) from exc
        selected = bars[-query.max_bars:]
        return GenericHistoryResponse(
            con_id=contract.conId, sec_type=contract.secType, symbol=contract.symbol,
            currency=contract.currency, exchange=contract.exchange, timeframe=query.timeframe,
            duration=query.duration, what_to_show=query.what_to_show.upper(), use_rth=query.use_rth,
            total_bars=len(bars), truncated=len(bars) > len(selected),
            bars=[self._normalize_historical_bar(bar) for bar in selected],
        )

    async def get_option_chains(self, query: OptionChainRequest) -> OptionChainsResponse:
        try:
            async with self._request_lock:
                underlying, chains = await self._client.option_chains(query)
        except ValueError:
            failed = True
        else:
            failed = False
        if failed:
            raise TradingValidationError("Option chain discovery failed")
        items = []
        for chain in chains[:query.max_chains]:
            raw_id = chain.underlyingConId
            if isinstance(raw_id, bool) or not (isinstance(raw_id, int) or
                    (isinstance(raw_id, str) and raw_id.isascii() and raw_id.isdecimal() and len(raw_id) <= 10)):
                raise TradingValidationError("Option chain underlying identity is invalid")
            if int(raw_id) != underlying.conId:
                raise TradingValidationError("Option chain underlying does not match resolved contract")
            expirations = sorted(set(chain.expirations))
            strikes = sorted({float(value) for value in chain.strikes if math.isfinite(float(value))})
            items.append(OptionChainItem(
                exchange=chain.exchange, underlying_con_id=int(raw_id),
                trading_class=chain.tradingClass, multiplier=chain.multiplier,
                expirations=expirations[:query.max_expirations], strikes=strikes[:query.max_strikes],
                total_expirations=len(expirations), total_strikes=len(strikes),
                truncated=len(expirations) > query.max_expirations or len(strikes) > query.max_strikes,
            ))
        return OptionChainsResponse(underlying_con_id=underlying.conId, underlying_symbol=underlying.symbol,
            underlying_sec_type=underlying.secType, chains=items, total_chains=len(chains),
            truncated=len(chains) > query.max_chains or any(item.truncated for item in items))

    async def get_generic_portfolio(self, requested_account: str | None = None) -> GenericPortfolioResponse:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            if requested_account:
                if requested_account not in accounts:
                    raise TradingValidationError("Requested account is not available in the broker session")
                account = requested_account
            elif len(accounts) == 1:
                account = accounts[0]
            else:
                raise TradingValidationError("Select an account when the broker session does not expose exactly one")
            portfolio = await self._client.portfolio()
            positions = await self._client.positions()
            await self._verify_risk_session(generation, accounts, "Broker session changed during portfolio observation")
        warnings = ["Broker snapshot completeness and valuation freshness have not been established."]
        for row in [*portfolio, *positions]:
            if not isinstance(row.account, str) or not row.account.strip():
                raise TradingValidationError("Broker portfolio or position lacks account identity")
        selected_portfolio = [row for row in portfolio if row.account == account]
        selected_positions = [row for row in positions if row.account == account]
        items = []
        for item in selected_portfolio:
            contract = item.contract
            quantity = self._normalize_optional_float(item.position)
            if quantity is None:
                raise TradingValidationError("Broker portfolio contains an invalid position quantity")
            if not contract.conId or contract.secType == "BAG":
                warnings.append("A portfolio item lacks a uniquely reconcilable contract ID (including BAG contracts).")
            items.append(GenericPortfolioItem(
                account=item.account, con_id=contract.conId, sec_type=contract.secType,
                symbol=contract.symbol, currency=contract.currency, exchange=contract.exchange,
                local_symbol=contract.localSymbol, trading_class=contract.tradingClass,
                expiry=contract.lastTradeDateOrContractMonth, strike=contract.strike,
                right=contract.right, multiplier=contract.multiplier,
                combo_legs=[ContractComboLeg(con_id=leg.conId, ratio=leg.ratio, action=leg.action,
                    exchange=leg.exchange, open_close=leg.openClose, short_sale_slot=leg.shortSaleSlot,
                    designated_location=leg.designatedLocation, exempt_code=leg.exemptCode)
                    for leg in contract.comboLegs],
                position=quantity, market_price=self._normalize_optional_float(item.marketPrice),
                market_value=self._normalize_optional_float(item.marketValue),
                average_cost=self._normalize_optional_float(item.averageCost),
                unrealized_pnl=self._normalize_optional_float(item.unrealizedPNL),
                realized_pnl=self._normalize_optional_float(item.realizedPNL),
            ))
        def identities(rows):
            result = []
            for row in rows:
                quantity = self._normalize_optional_float(row.position)
                if quantity is None:
                    raise TradingValidationError("Broker position contains an invalid quantity")
                if quantity:
                    result.append((row.contract.conId, row.contract.secType, quantity))
            return sorted(result)
        if identities(selected_positions) != identities(selected_portfolio):
            warnings.append("Portfolio cache does not match the broker positions snapshot.")
        if any(not row.contract.conId or row.contract.secType == "BAG" for row in selected_positions):
            warnings.append("At least one position cannot be uniquely reconciled by contract ID.")
        return GenericPortfolioResponse(account=account, items=items, reconciliation_complete=False, warnings=warnings)

    async def get_generic_open_orders(self, requested_account: str | None = None) -> GenericOpenOrdersResponse:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            if requested_account:
                if requested_account not in accounts:
                    raise TradingValidationError("Requested account is not available in the broker session")
                account = requested_account
            elif len(accounts) == 1:
                account = accounts[0]
            else:
                raise TradingValidationError("Select an account when the broker session does not expose exactly one")
            trades = await self._client.open_trades()
            await self._verify_risk_session(generation, accounts, "Broker session changed during open-order observation")
        warnings: list[str] = []
        orders = []
        for trade in trades:
            order, contract, status = trade.order, trade.contract, trade.orderStatus
            order_account = getattr(order, "account", "")
            if not isinstance(order_account, str) or not order_account.strip():
                # Keep the broker observation visible without assigning it to
                # the selected account. Some sessions return open orders with
                # an empty account even when a managed account is configured.
                warnings.append(
                    "An open order has no broker-reported account and is not attributed to the selected account."
                )
                order_account = None
            else:
                order_account = order_account.strip()
            if order_account is not None and order_account != account:
                continue
            quantity = self._normalize_optional_float(order.totalQuantity)
            if quantity is None or quantity < 0:
                raise TradingValidationError("Broker open order has invalid quantity")
            if not contract.conId or contract.secType == "BAG":
                warnings.append("An open order lacks a uniquely reconcilable contract ID (including BAG contracts).")
            orders.append(GenericOpenOrderItem(
                account=order_account or None, con_id=contract.conId, sec_type=contract.secType,
                symbol=contract.symbol, currency=contract.currency, exchange=contract.exchange,
                local_symbol=contract.localSymbol, trading_class=contract.tradingClass,
                expiry=contract.lastTradeDateOrContractMonth, strike=contract.strike, right=contract.right,
                multiplier=contract.multiplier,
                combo_legs=[ContractComboLeg(con_id=leg.conId, ratio=leg.ratio, action=leg.action,
                    exchange=leg.exchange, open_close=leg.openClose, short_sale_slot=leg.shortSaleSlot,
                    designated_location=leg.designatedLocation, exempt_code=leg.exemptCode)
                    for leg in contract.comboLegs],
                order_id=order.orderId, perm_id=order.permId, client_id=order.clientId,
                action=order.action, order_type=order.orderType, status=status.status,
                total_quantity=quantity, filled_quantity=self._normalize_optional_float(status.filled),
                remaining_quantity=self._normalize_optional_float(status.remaining),
                limit_price=self._normalize_optional_float(order.lmtPrice),
                stop_price=self._normalize_optional_float(order.auxPrice),
                time_in_force=order.tif, parent_id=order.parentId, oca_group=order.ocaGroup,
            ))
        return GenericOpenOrdersResponse(account=account, orders=orders, warnings=warnings)

    async def startup(self) -> None:
        initial_mode = self._settings.resolved_database_mode()
        initialize_database(self._settings.resolved_database_path(initial_mode))
        self._runtime.active_database_mode = initial_mode
        self._runtime.active_database_path = self._settings.resolved_database_path(initial_mode)
        self._load_persistent_state()
        if self._settings.auto_connect_on_startup:
            try:
                await self.ensure_connected()
            except TradingConnectionError as exc:
                self._log_reconnect_state(
                    "startup_degraded",
                    "IB auto-connect on startup failed; service will stay up in degraded mode: %s",
                    exc.message,
                )
        if self._settings.ib_auto_reconnect:
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def shutdown(self) -> None:
        self._shutdown_event.set()
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
        await self.disconnect()

    async def ensure_connected(self) -> None:
        try:
            await self._client.ensure_connected()
            self._sync_database_binding()
            self._runtime.last_broker_sync_at = datetime.now(UTC)
        except Exception as exc:
            detail = self._format_exception_detail(exc)
        else:
            return
        # Raising outside the handler avoids retaining the broker exception as
        # context, which could otherwise leak through formatted tracebacks.
        raise TradingConnectionError(f"Unable to connect to IB Gateway: {detail}")

    async def disconnect(self) -> None:
        await self._client.disconnect()

    async def probe(self) -> ConnectivityProbeResponse:
        ib_connected = self._client.is_connected()
        handshake_error: str | None = None
        candidates = self._client.connection_candidates()
        if not candidates:
            raise TradingConnectionError("No IB connection candidates are configured")
        probe_target = candidates[0]
        probe_host = self._client.connected_host or probe_target["host"]
        probe_port = self._client.connected_port or probe_target["port"]

        targets: list[ConnectivityProbeTargetResponse] = []
        for candidate in candidates:
            try:
                await self._client.probe_socket(
                    host=candidate["host"],
                    port=candidate["port"],
                )
                target_error = None
                target_reachable = True
            except Exception as exc:
                target_error = self._format_exception_detail(exc)
                target_reachable = False
            targets.append(ConnectivityProbeTargetResponse(
                backend=candidate["backend"],
                mode=candidate["mode"],
                host=candidate["host"],
                port=candidate["port"],
                tcp_reachable=target_reachable,
                error=target_error,
            ))

        tcp_reachable = any(target.tcp_reachable for target in targets)
        if not tcp_reachable:
            handshake_error = "tcp_probe_failed: no configured broker endpoint is reachable"
        elif not ib_connected:
            handshake_error = "api_handshake_not_established"

        return ConnectivityProbeResponse(
            host=probe_host,
            port=probe_port,
            client_id=self._settings.ib_client_id,
            tcp_reachable=tcp_reachable,
            ib_connected=ib_connected,
            handshake_error=handshake_error,
            targets=targets,
        )

    def public_health(self) -> PublicHealthResponse:
        connected = self._client.is_connected()
        return PublicHealthResponse(status="ready" if connected else "degraded", connected=connected)

    async def readiness(self) -> ReadinessResponse:
        connected = self._client.is_connected()
        accounts: list[str] = []
        stable = False
        if not connected:
            try:
                await self.ensure_connected()
            except Exception:
                connected = self._client.is_connected()
            else:
                connected = self._client.is_connected()

        if connected:
            generation = self._client._session_generation
            try:
                observed_accounts = list(await self._client.managed_accounts())
                stable = (self._client.is_connected() and self._client._session_generation == generation
                          and self._client.connected_mode in {"paper", "live"}
                          and (self._settings.ib_target_mode == "auto" or self._client.connected_mode == self._settings.ib_target_mode)
                          and bool(observed_accounts)
                          and all(isinstance(item, str) and item.strip() for item in observed_accounts)
                          and len(set(observed_accounts)) == len(observed_accounts))
                if stable:
                    accounts = observed_accounts
            except Exception as exc:
                self._logger.warning("Readiness check connected but managed_accounts failed: %s", self._format_exception_detail(exc))

        connected = self._client.is_connected()
        market_data_healthy = getattr(self._client, "market_data_observation_healthy", None)
        status = "ready" if connected and stable and market_data_healthy is not False else "degraded"
        return ReadinessResponse(
            status=status,
            connected=connected,
            build_revision=self._settings.build_revision,
            target_mode=self._settings.ib_target_mode,
            connected_mode=self._client.connected_mode if stable else None,
            host=(self._client.connected_host if stable else None) or self._client.connection_candidates()[0]["host"],
            port=(self._client.connected_port if stable else None) or self._client.connection_candidates()[0]["port"],
            client_id=self._settings.ib_client_id,
            managed_accounts=accounts,
            reconnect_state=self._runtime.reconnect_state,
            reconnect_interval_seconds=self._settings.ib_reconnect_interval_seconds,
            connection_failure_stage=getattr(self._client, "last_connection_failure_stage", None),
            connection_failure_category=getattr(self._client, "last_connection_failure_category", None),
            market_data_observation_healthy=market_data_healthy,
            market_data_decoder_failure_message_id=getattr(
                self._client, "market_data_decoder_failure_message_id", None
            ),
            approval_queue_count=self._approval_queue_count(),
            recent_policy_blocks=list(self._runtime.recent_policy_blocks),
        )

    def _sync_database_binding(self) -> None:
        mode = self._client.connected_mode
        if mode not in {"paper", "live"}:
            return
        target_path = self._settings.resolved_database_path(mode)
        if self._runtime.active_database_mode == mode and self._runtime.active_database_path == target_path:
            return
        initialize_database(target_path)
        self._runtime.active_database_mode = mode
        self._runtime.active_database_path = target_path
        self._load_persistent_state()
        self._logger.info("Switched trading persistence to mode=%s db=%s", mode, target_path)

    async def _reconnect_loop(self) -> None:
        delay = self._settings.ib_reconnect_interval_seconds
        while not self._shutdown_event.is_set():
            try:
                if not self._client.is_connected():
                    if self._runtime.reconnect_state not in {"startup_degraded", "disconnected", "retry_failed"}:
                        self._log_reconnect_state("disconnected", "IB bridge disconnected; attempting reconnect")
                    await self.ensure_connected()
                    self._log_reconnect_state(
                        "reconnected",
                        "IB reconnect successful mode=%s port=%s",
                        self._client.connected_mode,
                        self._client.connected_port,
                    )
                    delay = self._settings.ib_reconnect_interval_seconds
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._log_reconnect_state(
                    "retry_failed",
                    "IB reconnect attempt failed: %s; next retry in %.1fs",
                    self._format_exception_detail(exc),
                    self._settings.ib_reconnect_interval_seconds,
                )
                delay = self._settings.ib_reconnect_interval_seconds
                try:
                    await asyncio.wait_for(self._shutdown_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    continue

    def _log_reconnect_state(self, state: str, message: str, *args: object) -> None:
        if self._runtime.reconnect_state == state:
            return
        self._runtime.reconnect_state = state
        if state == "reconnected":
            self._logger.info(message, *args)
        else:
            self._logger.warning(message, *args)

    async def _cached_read(
        self,
        key: str,
        ttl_seconds: float,
        factory: Callable[[], Any],
    ) -> Any:
        now = datetime.now(UTC)
        async with self._read_cache_lock:
            cached = self._read_cache.get(key)
            if cached is not None and cached.expires_at > now:
                return cached.value
            inflight = self._read_inflight.get(key)
            if inflight is None:
                async def runner() -> Any:
                    result = factory()
                    if asyncio.iscoroutine(result):
                        return await result
                    return result

                inflight = asyncio.create_task(runner())
                self._read_inflight[key] = inflight

        try:
            value = await inflight
        except BaseException:
            async with self._read_cache_lock:
                current = self._read_inflight.get(key)
                if current is inflight:
                    self._read_inflight.pop(key, None)
            raise

        async with self._read_cache_lock:
            self._read_cache[key] = ReadCacheEntry(
                value=value,
                expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
            )
            current = self._read_inflight.get(key)
            if current is inflight:
                self._read_inflight.pop(key, None)
        return value

    async def _account_cache_generation(self) -> int:
        async with self._request_lock:
            await self._client.ensure_connected()
            if not self._client.is_connected():
                raise TradingValidationError("Broker session unavailable for account observation")
            return self._client._session_generation

    def _assert_account_cache_generation(self, generation: int) -> None:
        if not self._client.is_connected() or self._client._session_generation != generation:
            raise TradingValidationError("Broker session changed during account observation")

    async def get_account_summary(self) -> AccountSummaryResponse:
        generation = await self._account_cache_generation()
        async def factory() -> AccountSummaryResponse:
            async with self._request_lock:
                self._assert_account_cache_generation(generation)
                summary = await self._client.account_summary()
                self._assert_account_cache_generation(generation)
                return AccountSummaryResponse(
                    account_values=[
                        AccountValue(tag=item.tag, value=item.value, currency=item.currency, account=item.account)
                        for item in summary
                    ]
                )

        result = cast(AccountSummaryResponse, await self._cached_read(f"account_summary:session={generation}", 2.0, factory))
        self._assert_account_cache_generation(generation)
        return result

    async def get_account_pnl(self, *, account: str | None = None, model_code: str = "") -> AccountPnLResponse:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            resolved_account = account or (accounts[0] if len(accounts) == 1 else None)
            if not resolved_account or resolved_account not in accounts:
                raise TradingValidationError("Select a managed broker account for P&L")
            pnl, observed_at = await self._client.account_pnl(account=resolved_account, model_code=model_code)
            await self._verify_risk_session(generation, accounts, "Broker session changed during P&L observation")
            if (pnl is None) != (observed_at is None):
                raise TradingValidationError("Broker P&L observation is incomplete")
            if pnl is not None and (pnl.account != resolved_account or pnl.modelCode != model_code):
                raise TradingValidationError("Broker P&L identity does not match the requested account")
            return AccountPnLResponse(
                account=str(getattr(pnl, "account", None) or resolved_account),
                model_code=str(getattr(pnl, "modelCode", None) or model_code),
                daily_pnl=self._normalize_optional_float(getattr(pnl, "dailyPnL", None)),
                unrealized_pnl=self._normalize_optional_float(getattr(pnl, "unrealizedPnL", None)),
                realized_pnl=self._normalize_optional_float(getattr(pnl, "realizedPnL", None)),
                observed_at=observed_at.isoformat() if observed_at else None,
                notice=("Timestamp is local receipt time, not broker data time; completeness and ongoing freshness are unverified."
                        if observed_at else "No fresh broker P&L callback arrived before timeout; values are unavailable."),
            )

    async def get_symbol_pnl(
        self,
        spec: InstrumentContractSpec,
        *,
        account: str | None = None,
        model_code: str = "",
    ) -> SymbolPnLResponse:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            resolved_account = account or (accounts[0] if len(accounts) == 1 else None)
            if not resolved_account or resolved_account not in accounts:
                raise TradingValidationError("Select a managed broker account for P&L")
            contract = await self._client.qualify_contract(spec)
            await self._verify_risk_session(generation, accounts, "Broker session changed during P&L observation")
            if not contract.conId or contract.conId <= 0:
                raise TradingValidationError("P&L requires a qualified broker contract ID")
            pnl, observed_at = await self._client.symbol_pnl_single(
                account=resolved_account,
                model_code=model_code,
                con_id=int(contract.conId),
            )
            await self._verify_risk_session(generation, accounts, "Broker session changed during P&L observation")
            if (pnl is None) != (observed_at is None):
                raise TradingValidationError("Broker P&L observation is incomplete")
            if pnl is not None and (pnl.account != resolved_account or pnl.modelCode != model_code
                                    or pnl.conId != contract.conId):
                raise TradingValidationError("Broker P&L identity does not match the requested position")
            return SymbolPnLResponse(
                instrument_type=spec.instrument_type,
                account=str(getattr(pnl, "account", None) or resolved_account),
                model_code=str(getattr(pnl, "modelCode", None) or model_code),
                con_id=int(getattr(pnl, "conId", None) or contract.conId),
                symbol=contract.symbol,
                exchange=contract.exchange,
                currency=contract.currency,
                primary_exchange=getattr(contract, "primaryExchange", None),
                daily_pnl=self._normalize_optional_float(getattr(pnl, "dailyPnL", None)),
                unrealized_pnl=self._normalize_optional_float(getattr(pnl, "unrealizedPnL", None)),
                realized_pnl=self._normalize_optional_float(getattr(pnl, "realizedPnL", None)),
                position=self._normalize_optional_float(getattr(pnl, "position", None)),
                value=self._normalize_optional_float(getattr(pnl, "value", None)),
                observed_at=observed_at.isoformat() if observed_at else None,
                notice=("Timestamp is local receipt time, not broker data time; completeness and ongoing freshness are unverified."
                        if observed_at else "No fresh broker P&L callback arrived before timeout; values are unavailable."),
            )

    async def get_generic_contract_pnl(self, query: GenericContractPnLRequest) -> GenericContractPnLResponse:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            account = query.account or (accounts[0] if len(accounts) == 1 else None)
            if not account or account not in accounts:
                raise TradingValidationError("Select a managed broker account for P&L")
            details = await self._client.discover_contracts(ContractDiscoveryRequest(
                con_id=query.con_id, exchange=query.exchange))
            matches = [item.contract for item in details if item.contract is not None
                       and item.contract.conId == query.con_id]
            if len(matches) != 1 or not matches[0].secType or matches[0].secType in {'BAG', 'CONTFUT'}:
                raise TradingValidationError("P&L requires one unique non-combination position contract")
            contract = matches[0]
            if contract.secType in DISCOVERY_ONLY_SEC_TYPES:
                raise TradingValidationError("P&L is unsupported for discovery-only contract types")
            await self._verify_risk_session(generation, accounts, "Broker session changed before contract P&L observation")
            pnl, observed_at = await self._client.observe_generic_pnl_single(account=account, model_code=query.model_code,
                                                                    con_id=query.con_id)
            await self._verify_risk_session(generation, accounts, "Broker session changed during contract P&L observation")
            if (pnl is None) != (observed_at is None):
                raise TradingValidationError("Broker P&L observation is incomplete")
            if pnl is not None and (pnl.account != account or pnl.modelCode != query.model_code
                                    or pnl.conId != query.con_id):
                raise TradingValidationError("Broker P&L identity does not match the requested position")
            return GenericContractPnLResponse(account=account, model_code=query.model_code,
                con_id=query.con_id, sec_type=contract.secType, symbol=contract.symbol,
                exchange=query.exchange.upper(), contract_currency=contract.currency,
                position=self._normalize_optional_float(getattr(pnl, 'position', None)),
                value=self._normalize_optional_float(getattr(pnl, 'value', None)),
                daily_pnl=self._normalize_optional_float(getattr(pnl, 'dailyPnL', None)),
                unrealized_pnl=self._normalize_optional_float(getattr(pnl, 'unrealizedPnL', None)),
                realized_pnl=self._normalize_optional_float(getattr(pnl, 'realizedPnL', None)),
                observed_at=observed_at.isoformat() if observed_at else None,
                notice=("No new broker callback arrived; values and value currency are unavailable. "
                        "This is not product risk or trading approval." if observed_at is None else
                        "Local receipt time is not broker data time; value and P&L currencies, completeness "
                        "and freshness are not independently verified. This is not product risk or trading approval."))

    async def get_pnl_subscriptions(self) -> PnLSubscriptionsResponse:
        async with self._request_lock:
            account_pnls, symbol_pnls = await self._client.pnl_subscriptions()
            subscriptions: list[PnLSubscriptionItem] = []
            subscriptions.extend(
                PnLSubscriptionItem(
                    kind="account",
                    account=str(getattr(pnl, "account", "")),
                    model_code=str(getattr(pnl, "modelCode", "") or ""),
                    con_id=None,
                )
                for pnl in account_pnls
            )
            subscriptions.extend(
                PnLSubscriptionItem(
                    kind="symbol",
                    account=str(getattr(pnl, "account", "")),
                    model_code=str(getattr(pnl, "modelCode", "") or ""),
                    con_id=int(getattr(pnl, "conId", 0) or 0),
                )
                for pnl in symbol_pnls
            )
            return PnLSubscriptionsResponse(subscriptions=subscriptions)

    async def cancel_pnl_subscription(self, request: CancelPnLSubscriptionRequest) -> CancelPnLSubscriptionResponse:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            if request.account not in accounts:
                raise TradingValidationError("Select a managed broker account for P&L")
            await self._verify_risk_session(generation, accounts, "Broker session changed before P&L cancellation")
            requested = await self._client.cancel_pnl_subscription(account=request.account,
                model_code=request.model_code, con_id=request.con_id, expected_generation=generation, expected_accounts=accounts)
            await self._verify_risk_session(generation, accounts, "Broker session changed during P&L cancellation")
            return CancelPnLSubscriptionResponse(cancellation_requested=requested)

    async def get_supported_instrument_types(self) -> SupportedInstrumentTypesResponse:
        return SupportedInstrumentTypesResponse(
            supported_instrument_types=list_supported_instrument_types(),
            default_instrument_type=InstrumentType.STOCK,
            generic_tools_preferred=True,
            compatibility_wrappers={
                "stock": [
                    "trading_qualify_stock_contract",
                    "trading_stock_quote",
                    "trading_market_snapshot",
                ]
            },
        )

    async def get_news_providers(self, *, source: str = "ib") -> NewsProvidersResponse:
        async def factory() -> NewsProvidersResponse:
            async with self._request_lock:
                adapter = get_news_adapter(source)
                return await adapter.list_providers(self._client)

        return cast(NewsProvidersResponse, await self._cached_read(f"news_providers:{source}", 30.0, factory))

    async def get_historical_news(
        self,
        request: HistoricalNewsRequest,
        *,
        source: str = "ib",
    ) -> HistoricalNewsResponse:
        cache_key = (
            f"historical_news:{source}:{request.con_id or '-'}:{request.contract_sec_type}:"
            f"{request.instrument_type}:{request.symbol}:{request.exchange}:"
            f"{request.currency}:{request.primary_exchange or '-'}:{'+'.join(request.provider_codes)}:"
            f"{request.start_date_time}:{request.end_date_time}:{request.total_results}"
        )

        async def factory() -> HistoricalNewsResponse:
            async with self._request_lock:
                adapter = get_news_adapter(source)
                return await adapter.get_historical_news(self._client, request)

        return cast(HistoricalNewsResponse, await self._cached_read(cache_key, 15.0, factory))

    async def get_news_article(
        self,
        *,
        provider_code: str,
        article_id: str,
        source: str = "ib",
    ) -> NewsArticleResponse:
        cache_key = f"news_article:{source}:{provider_code}:{article_id}"

        async def factory() -> NewsArticleResponse:
            async with self._request_lock:
                adapter = get_news_adapter(source)
                return await adapter.get_article(
                    self._client,
                    provider_code=provider_code,
                    article_id=article_id,
                )

        return cast(NewsArticleResponse, await self._cached_read(cache_key, 300.0, factory))

    def _paper_submission_binding_ready(self) -> bool:
        # No account-wide freshness and FX-completeness proof exists yet.
        # Configuration and a broker binding alone cannot enable submission.
        return False

    async def get_policy_profile(self) -> PolicyProfileResponse:
        profile = self._policy_profile()
        return PolicyProfileResponse(
            policy_mode=profile.name,
            connected_mode=self._client.connected_mode,
            target_mode=self._settings.ib_target_mode,
            max_trade_notional=profile.max_trade_notional,
            max_position_notional=profile.max_position_notional,
            max_symbol_concentration_pct=profile.max_symbol_concentration_pct,
            max_daily_new_exposure=profile.max_daily_new_exposure,
            max_open_orders_per_symbol=profile.max_open_orders_per_symbol,
            block_delayed_market_orders=profile.block_delayed_market_orders,
            risk_allow_orders_without_quote=self._settings.risk_allow_orders_without_quote,
            max_market_spread_bps=profile.max_market_spread_bps,
            require_limit_for_wide_spread=profile.require_limit_for_wide_spread,
            wide_spread_bps=profile.wide_spread_bps,
            require_approval_for_all=profile.require_approval_for_all,
            approval_trade_notional=profile.approval_trade_notional,
            paper_order_submission_enabled=self._paper_submission_binding_ready(),
            live_order_submission_enabled=False,
            paper_order_submission_configured=self._settings.allow_paper_orders,
            live_order_submission_configured=self._settings.allow_live_orders,
        )

    async def get_positions(self) -> list[PositionResponse]:
        generation = await self._account_cache_generation()
        async def factory() -> list[PositionResponse]:
            async with self._request_lock:
                self._assert_account_cache_generation(generation)
                positions = await self._client.positions()
                self._assert_account_cache_generation(generation)
                responses = [
                    PositionResponse(
                        instrument_type=self._instrument_type_if_supported(item.contract),
                        sec_type=str(getattr(item.contract, "secType", "") or ""),
                        account=item.account,
                        con_id=item.contract.conId if item.contract.conId > 0 else None,
                        symbol=item.contract.symbol,
                        exchange=item.contract.exchange,
                        primary_exchange=getattr(item.contract, 'primaryExchange', None) or None,
                        local_symbol=str(getattr(item.contract, "localSymbol", "") or ""),
                        trading_class=str(getattr(item.contract, "tradingClass", "") or ""),
                        expiry=str(getattr(item.contract, "lastTradeDateOrContractMonth", "") or ""),
                        strike=self._normalize_optional_float(getattr(item.contract, "strike", None)),
                        right=str(getattr(item.contract, "right", "") or ""),
                        multiplier=str(getattr(item.contract, "multiplier", "") or ""),
                        currency=item.contract.currency,
                        position=float(item.position),
                        average_cost=float(item.avgCost),
                    )
                    for item in positions
                ]
                for response in responses:
                    self._record_position_snapshot(response, source="broker_positions")
                return responses

        result = cast(list[PositionResponse], await self._cached_read(f"positions:session={generation}", 2.0, factory))
        self._assert_account_cache_generation(generation)
        return result

    async def get_open_orders(self) -> list[OpenOrderResponse]:
        generation = await self._account_cache_generation()
        async def factory() -> list[OpenOrderResponse]:
            async with self._request_lock:
                self._assert_account_cache_generation(generation)
                trades = await self._client.open_trades()
                self._assert_account_cache_generation(generation)
                return [self._open_order_response(trade) for trade in trades]

        result = cast(list[OpenOrderResponse], await self._cached_read(f"open_orders:session={generation}", 2.0, factory))
        self._assert_account_cache_generation(generation)
        return result

    async def get_broker_execution_snapshot(self, requested_account: str | None = None) -> BrokerExecutionSnapshot:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            account = requested_account or (accounts[0] if len(accounts) == 1 else None)
            if not account or account not in accounts:
                raise TradingValidationError("Select an available broker account")
            broker = self._client.ib
            broker_mode = getattr(self._client, "connected_mode", None)
            if broker_mode not in ("paper", "live"):
                raise TradingValidationError("Broker mode is unavailable for execution snapshot")
            try:
                observed, revision_supported = await self._client.request_execution_snapshot(account=account)
            except asyncio.TimeoutError as exc:
                raise TradingConnectionError("Broker execution snapshot timed out; reconnect before retrying") from exc
            if self._client.ib is not broker:
                raise TradingValidationError("Broker session changed while reading execution snapshot")
            await self._verify_risk_session(generation, accounts, "Broker session changed while reading execution snapshot")
            if self._client.ib is not broker:
                raise TradingValidationError("Broker session changed while reading execution snapshot")
            if getattr(self._client, "connected_mode", None) != broker_mode:
                raise TradingValidationError("Broker mode changed while reading execution snapshot")
        if isinstance(observed, BoundedExecutions):
            fills = observed.fills
            observed_count = observed.observed_at_least
            truncated = observed.truncated
            requested_since = observed.requested_since
        else:
            # Test doubles and older integrations can return a list; its
            # length is exact but output is still capped at 2,000 below.
            fills = observed
            observed_count = len(fills)
            truncated = len(fills) > 2000
            requested_since = None
        rows = []
        execution_ids: set[str] = set()
        for fill in fills:
            execution, contract = fill.execution, fill.contract
            execution_id = getattr(execution, "execId", None)
            if getattr(execution, "acctNumber", None) != account:
                raise TradingValidationError("Execution snapshot contains a missing or mismatched account")
            if not isinstance(execution_id, str) or not execution_id.strip() or execution_id in execution_ids:
                raise TradingValidationError("Execution snapshot contains missing or duplicate execution IDs")
            execution_ids.add(execution_id)
            try:
                quantity, price = Decimal(str(execution.shares)), Decimal(str(execution.price))
                if not quantity.is_finite() or quantity <= 0 or not price.is_finite():
                    raise ValueError("invalid quantity or price")
            except (InvalidOperation, ValueError, TypeError) as exc:
                raise TradingValidationError("Execution snapshot contains an invalid quantity or price") from exc
            if len(rows) < 2000:
                con_id = getattr(contract, "conId", None)
                def identifier(name):
                    value = getattr(execution, name, None)
                    return value if isinstance(value, int) and not isinstance(value, bool) else None
                timestamp = getattr(execution, "time", None)
                sec_type = str(getattr(contract, "secType", "") or "")
                raw_strike = getattr(contract, "strike", None)
                strike = None
                try:
                    value = (Decimal(str(raw_strike)) if isinstance(raw_strike, (int, float, Decimal))
                             and not isinstance(raw_strike, bool) else None)
                    # IB's unset sentinel is extremely large. A zero default on
                    # non-option contracts is not evidence of a strike.
                    if (value is not None and value.is_finite() and value.copy_abs() < Decimal("1e100")
                            and (value != 0 or sec_type.upper() in {"OPT", "FOP", "WAR", "IOPT"})):
                        strike = str(value)
                except (InvalidOperation, TypeError, ValueError):
                    pass
                source_legs = getattr(contract, "comboLegs", None)
                leg_count = len(source_legs) if isinstance(source_legs, (list, tuple)) else None
                legs = []
                for leg in (source_legs[:16] if leg_count is not None else []):
                    def leg_integer(name):
                        value = getattr(leg, name, None)
                        return value if isinstance(value, int) and not isinstance(value, bool) else None
                    leg_con_id = leg_integer("conId")
                    if leg_con_id is not None and not 0 < leg_con_id < 2147483647:
                        leg_con_id = None
                    legs.append(BrokerExecutionLegObservation(
                        contract_id=leg_con_id, ratio=leg_integer("ratio"),
                        action=str(getattr(leg, "action", "") or ""), exchange=str(getattr(leg, "exchange", "") or ""),
                        open_close=leg_integer("openClose"), short_sale_slot=leg_integer("shortSaleSlot"),
                        designated_location=str(getattr(leg, "designatedLocation", "") or ""), exempt_code=leg_integer("exemptCode")))
                neutral_contract = getattr(contract, "deltaNeutralContract", None)
                delta_neutral = None
                if neutral_contract is not None:
                    if type(neutral_contract) is not DeltaNeutralContract:
                        raise TradingValidationError("Execution snapshot contains invalid delta-neutral metadata")
                    try:
                        delta_neutral = BrokerExecutionDeltaNeutralObservation(
                            contract_id=neutral_contract.conId,
                            delta=neutral_contract.delta,
                            price=neutral_contract.price,
                        )
                    except Exception:
                        raise TradingValidationError(
                            "Execution snapshot contains invalid delta-neutral metadata"
                        ) from None
                rows.append(BrokerExecutionObservation(
                    execution_id=execution_id, account=account, client_id=identifier("clientId"),
                    order_id=identifier("orderId"), permanent_id=identifier("permId"),
                    order_reference=getattr(execution, "orderRef", None) or None,
                    contract_id=con_id if isinstance(con_id, int) and not isinstance(con_id, bool) and con_id > 0 else None,
                    security_type=sec_type, symbol=str(getattr(contract, "symbol", "") or ""),
                    local_symbol=str(getattr(contract, "localSymbol", "") or ""), trading_class=str(getattr(contract, "tradingClass", "") or ""),
                    contract_exchange=str(getattr(contract, "exchange", "") or ""), execution_exchange=str(getattr(execution, "exchange", "") or ""),
                    expiry=str(getattr(contract, "lastTradeDateOrContractMonth", "") or ""), strike=strike,
                    right=str(getattr(contract, "right", "") or ""), combo_legs=legs, combo_legs_observed_count=leg_count,
                    combo_legs_truncated=leg_count is not None and leg_count > len(legs),
                    delta_neutral=delta_neutral,
                    model_code=str(getattr(execution, "modelCode", "") or ""),
                    pending_price_revision=getattr(execution, "pendingPriceRevision", None) if revision_supported and isinstance(getattr(execution, "pendingPriceRevision", None), bool) else None,
                    currency=str(getattr(contract, "currency", "") or ""), multiplier=str(getattr(contract, "multiplier", "") or ""),
                    side=str(getattr(execution, "side", "") or ""), quantity=str(quantity), price=str(price),
                    executed_at=str(timestamp) if timestamp is not None else None))
        correction_candidates: dict[tuple[str, str, int, int, int, int, str], list[str]] = {}
        for row in rows:
            # IBKR documents correction IDs as differing only in the numeric
            # suffix after the final period. Treat that as a hint only, and
            # require complete order + contract identity before grouping.
            prefix, separator, suffix = row.execution_id.rpartition(".")
            if (not separator or not prefix or not suffix or not suffix.isascii() or not suffix.isdigit()
                    or row.contract_id is None or not row.security_type
                    or row.client_id is None or row.client_id < 0
                    or row.order_id is None or row.order_id <= 0
                    or row.permanent_id is None or row.permanent_id <= 0
                    or row.security_type.upper() == "BAG"):
                continue
            key = (row.account, prefix, row.contract_id, row.client_id, row.order_id,
                   row.permanent_id, row.security_type.upper())
            correction_candidates.setdefault(key, []).append(row.execution_id)
        possible_correction_groups = sorted(
            (sorted(ids) for ids in correction_candidates.values() if len(ids) > 1),
            key=lambda ids: (ids[0], len(ids)),
        )
        return BrokerExecutionSnapshot(account=account, broker_mode=broker_mode, observed_at=datetime.now(UTC),
                                       requested_since=requested_since, observed_count=observed_count,
                                       observed_count_is_lower_bound=truncated and isinstance(observed, BoundedExecutions),
                                       truncated=truncated, executions=rows,
                                       possible_correction_groups=possible_correction_groups)

    async def get_daily_exposure_read(self, requested_account: str | None = None) -> DailyExposureReadResponse:
        """Read a pre-provisioned local ledger for one stable broker account."""
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if (not accounts or any(not isinstance(a, str) or not a.strip() or a != a.strip() for a in accounts)
                    or len(set(accounts)) != len(accounts)):
                raise TradingValidationError("Broker accounts are unavailable or ambiguous")
            account = requested_account if requested_account is not None else (accounts[0] if len(accounts) == 1 else None)
            mode = self._client.connected_mode
            broker = self._client.ib
            if not account or account not in accounts or mode not in {"paper", "live"}:
                raise TradingValidationError("Select a verified broker account and mode")
            if mode == "paper" and not account.startswith("DU"):
                raise TradingValidationError("Paper account identity is invalid")
            at = datetime.now(UTC)
            try:
                ledger = DailyExposureLedger(self._settings.resolved_daily_exposure_ledger_path(mode),
                                             broker_mode=mode, read_only=True)
                state = ledger.snapshot(account, at)
                audit = ledger.audit_reservations(account)
            except LedgerError:
                raise TradingValidationError("Local exposure ledger is unavailable or invalid") from None
            await self._verify_risk_session(generation, accounts, "Broker session changed during ledger read")
            if self._client.ib is not broker or self._client.connected_mode != mode:
                raise TradingValidationError("Broker session changed during ledger read")
            return DailyExposureReadResponse(broker_mode=mode, currency=state["currency"],
                trading_day=state["trading_day"], reserved_micros=state["reserved_micros"],
                filled_micros=state["filled_micros"], observed_at=at, reservation_audit=audit)

    async def get_broker_ledger_comparison(
        self, requested_account: str | None = None,
    ) -> BrokerLedgerComparisonResponse:
        snapshot = await self.get_broker_execution_snapshot(requested_account=requested_account)
        if snapshot.broker_mode not in {"paper", "live"}:
            raise TradingValidationError("Broker mode is unavailable for ledger comparison")
        from app.services.risk.fill_attribution import attributable_requests
        # Broker single-order references include the adapter's exact leg
        # suffix. The journal stores the unsuffixed request reference.
        references = {row.order_reference[:-2] for row in snapshot.executions
                      if isinstance(row.order_reference, str) and row.order_reference.endswith('-0')}
        intents = []
        ordered = sorted(references)
        for offset in range(0, len(ordered), 500):
            intents.extend(SubmissionIntent.select().where(
                (SubmissionIntent.account == snapshot.account)
                & SubmissionIntent.broker_reference.in_(ordered[offset:offset + 500])))
        matches = attributable_requests(snapshot.executions, intents)
        path = self._settings.resolved_daily_exposure_ledger_path(snapshot.broker_mode)
        try:
            ledger = DailyExposureLedger(path, broker_mode=snapshot.broker_mode, read_only=True)
            result = compare_stock_observations(ledger, snapshot, account=snapshot.account, request_ids=matches)
        except LedgerError as exc:
            self._logger.warning("Broker ledger comparison unavailable: %s", type(exc).__name__)
            raise TradingValidationError("Local execution evidence is unavailable or ambiguous") from exc
        attributable = len(matches)
        return BrokerLedgerComparisonResponse(
            attributable_execution_count=attributable,
            broker_mode=snapshot.broker_mode,
            broker_observed_at=snapshot.observed_at,
            compared_at=result["compared_at"],
            observed_count=result["observed_count"],
            local_total_count=result["local_total_count"],
            exact_evidence_count=result["exact_evidence_count"],
            observed_not_recorded_count=result["observed_not_recorded_count"],
            conflicting_count=result["conflicting_count"],
            local_not_observed_count=result["local_not_observed_count"],
            samples_truncated=result["samples_truncated"],
        )

    async def get_recent_executions(self, requested_account: str | None = None) -> list[ExecutionReportResponse]:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            if requested_account:
                if requested_account not in accounts:
                    raise TradingValidationError("Requested account is not available in the broker session")
                account = requested_account
            elif len(accounts) == 1 and accounts[0]:
                account = accounts[0]
            else:
                raise TradingValidationError("Select an account when the broker session does not expose exactly one")
            fills = await self._client.fills()
            await self._verify_risk_session(generation, accounts, "Broker session changed while reading executions")
        if any(not isinstance(getattr(fill.execution, "acctNumber", None), str) or not fill.execution.acctNumber.strip() for fill in fills):
            raise TradingValidationError("A cached execution lacks account identity")
        selected = [fill for fill in fills if fill.execution.acctNumber == account][-25:]
        reports: list[ExecutionReportResponse] = []
        for fill in selected:
            contract, execution = fill.contract, fill.execution
            sec_type = str(getattr(contract, "secType", "") or "").upper()
            shares = self._normalize_optional_float(execution.shares)
            price = self._normalize_optional_float(execution.price)
            if shares is None or shares <= 0 or price is None:
                raise TradingValidationError("A cached execution has invalid quantity or price")
            contract_id = getattr(contract, "conId", 0)
            if not isinstance(contract_id, int) or isinstance(contract_id, bool) or contract_id < 0:
                contract_id = 0
            reports.append(ExecutionReportResponse(
                instrument_type=(InstrumentType.STOCK if sec_type == "STK" else
                                 InstrumentType.FOREX if sec_type in {"CASH", "FOREX"} else None),
                sec_type=sec_type, contract_id=contract_id, account=account,
                execution_id=getattr(execution, "execId", "") or None,
                client_id=getattr(execution, "clientId", None),
                order_reference=getattr(execution, "orderRef", "") or None,
                symbol=contract.symbol, side=execution.side, shares=shares, price=price,
                time=str(execution.time),
                order_id=str(execution.orderId) if execution.orderId is not None else None,
                perm_id=str(execution.permId) if execution.permId is not None else None,
            ))
        return reports

    async def get_legacy_missing_audit(self):
        from app.services.legacy_fill_audit import audit_legacy_missing
        rows = list(OrderLifecycleRecord.select().where(
            (OrderLifecycleRecord.source_event_type == "broker_reconcile_missing")
            | (OrderLifecycleRecord.latest_status == "BrokerMissing"))
            .order_by(OrderLifecycleRecord.updated_at.desc(), OrderLifecycleRecord.event_id.desc()).limit(2001))
        return audit_legacy_missing(rows[:2000], truncated=len(rows) > 2000)

    async def get_legacy_fill_audit(self):
        from app.services.legacy_fill_audit import audit_legacy_fills
        rows = list(OrderLifecycleRecord.select().where(OrderLifecycleRecord.source_event_type == "broker_fill")
                    .order_by(OrderLifecycleRecord.updated_at.desc(), OrderLifecycleRecord.event_id.desc()).limit(2001))
        return audit_legacy_fills(rows[:2000], truncated=len(rows) > 2000)

    async def get_order_history(self, limit: int = 50, symbol: str | None = None) -> list[OrderLifecycleEventResponse]:
        query = cast(
            ModelSelect,
            OrderLifecycleRecord.select().order_by(OrderLifecycleRecord.updated_at.desc()).limit(max(limit, 0)),
        )
        if symbol:
            query = cast(ModelSelect, query.where(OrderLifecycleRecord.symbol == symbol))
        events: list[OrderLifecycleEventResponse] = []
        rows: list[OrderLifecycleRecord] = list(query)
        for row in reversed(rows):
            payload = _json_object(row.payload_json)
            legacy_fill_event = row.source_event_type == "broker_fill"
            legacy_missing_event = row.source_event_type == "broker_reconcile_missing" or row.latest_status == "BrokerMissing"
            events.append(
                OrderLifecycleEventResponse(
                    instrument_type=(None if legacy_fill_event
                                     else str(payload.get("instrument_type", "stock"))),
                    event_id=row.event_id,
                    order_id=row.order_id,
                    symbol=row.symbol,
                    action=row.action,
                    order_type=row.order_type,
                    # Older releases wrote each observed execution as a Filled
                    # lifecycle event. A single cached fill does not establish
                    # the order's final status or its total quantity. Preserve
                    # stored evidence in payload, but do not project it into
                    # authoritative lifecycle fields on read.
                    quantity=(None if legacy_fill_event or legacy_missing_event
                              else self._deserialize_optional_float(row.quantity)),
                    limit_price=self._deserialize_optional_float(row.limit_price),
                    stop_price=self._deserialize_optional_float(row.stop_price),
                    time_in_force=row.time_in_force,
                    latest_status=("UNKNOWN" if legacy_fill_event or legacy_missing_event else row.latest_status),
                    client_request_id=row.client_request_id,
                    source_event_type=row.source_event_type,
                    updated_at=cast(datetime, row.updated_at).isoformat(),
                    payload=payload,
                    notice=("Legacy broker_fill event is an observation only; its historical status and quantity "
                            "do not establish final order status or total order quantity."
                            if legacy_fill_event else
                            "Legacy broker-missing observation does not establish cancellation or final order status."
                            if legacy_missing_event else None),
                )
            )
        return events

    async def get_position_history(self, limit: int = 50, symbol: str | None = None) -> list[PositionSnapshotResponse]:
        query = cast(
            ModelSelect,
            PositionSnapshotRecord.select().order_by(PositionSnapshotRecord.captured_at.desc()).limit(max(limit, 0)),
        )
        if symbol:
            query = cast(ModelSelect, query.where(PositionSnapshotRecord.symbol == symbol))
        history: list[PositionSnapshotResponse] = []
        rows: list[PositionSnapshotRecord] = list(query)
        for row in reversed(rows):
            history.append(
                PositionSnapshotResponse(
                    instrument_type="stock",
                    snapshot_id=row.snapshot_id,
                    symbol=row.symbol,
                    account=row.account,
                    exchange=row.exchange,
                    currency=row.currency,
                    position=self._deserialize_optional_float(row.position) or 0.0,
                    average_cost=self._deserialize_optional_float(row.average_cost),
                    captured_at=cast(datetime, row.captured_at).isoformat(),
                    source=row.source,
                )
            )
        return history

    async def get_execution_quality(self, order_id: str, *, requested_account: str | None = None,
                                    client_id: int | None = None) -> ExecutionQualityResponse:
        if not re.fullmatch(r"[0-9]{1,10}", order_id):
            raise TradingValidationError("Order ID must be a numeric broker order ID")
        if client_id is not None and (isinstance(client_id, bool) or not isinstance(client_id, int) or client_id < 0):
            raise TradingValidationError("Client ID must be a non-negative integer")
        if requested_account is not None and not requested_account.strip():
            raise TradingValidationError("Account must not be blank")
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            if requested_account:
                if requested_account not in accounts:
                    raise TradingValidationError("Requested account is not available in the broker session")
                account = requested_account
            elif len(accounts) == 1 and accounts[0]:
                account = accounts[0]
            else:
                raise TradingValidationError("Select an account when the broker session does not expose exactly one")
            fills = await self._client.fills()
            await self._verify_risk_session(generation, accounts, "Broker session changed while reading executions")
            if getattr(self._client, "execution_price_revision_supported", False) is not True:
                raise TradingValidationError("Execution price revision state is unavailable for this broker protocol")
        selected = []
        for fill in fills:
            execution = fill.execution
            if str(getattr(execution, "orderId", "")) != order_id:
                continue
            fill_account = getattr(execution, "acctNumber", "")
            if not isinstance(fill_account, str) or not fill_account.strip():
                raise TradingValidationError("Matching execution lacks account identity")
            if fill_account != account:
                continue
            fill_client = getattr(execution, "clientId", None)
            if isinstance(fill_client, bool) or not isinstance(fill_client, int) or fill_client < 0:
                raise TradingValidationError("Matching execution lacks a valid client ID")
            if client_id is None or fill_client == client_id:
                selected.append(fill)
        if not selected:
            raise TradingValidationError("No matching cached execution is visible for this account and client")
        clients = {fill.execution.clientId for fill in selected}
        perm_ids = {getattr(fill.execution, "permId", None) for fill in selected}
        contracts = {(getattr(fill.contract, "conId", 0), str(getattr(fill.contract, "secType", "") or "").upper()) for fill in selected}
        if (len(clients) != 1 or len(perm_ids) != 1 or len(contracts) != 1
                or any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in perm_ids)
                or any(isinstance(con_id, bool) or not isinstance(con_id, int) or con_id <= 0 or not sec_type or sec_type == "BAG"
                       for con_id, sec_type in contracts)):
            raise TradingValidationError("Execution identity is ambiguous; verify account, client, permanent ID and contract")
        seen_ids: set[str] = set()
        correction_roots: set[str] = set()
        values: list[tuple[float, float]] = []
        sides: set[str] = set()
        for fill in selected:
            execution = fill.execution
            execution_id = getattr(execution, "execId", "")
            if not isinstance(execution_id, str) or not execution_id or execution_id in seen_ids:
                raise TradingValidationError("Execution IDs are missing or duplicated")
            seen_ids.add(execution_id)
            root, separator, suffix = execution_id.rpartition(".")
            if separator and suffix.isdigit():
                if root in correction_roots:
                    raise TradingValidationError("Execution corrections require broker reconciliation")
                correction_roots.add(root)
            if getattr(execution, "pendingPriceRevision", None) is not False:
                raise TradingValidationError("Execution price revision state is pending or unavailable")
            shares = self._normalize_optional_float(execution.shares)
            price = self._normalize_optional_float(execution.price)
            side = self._normalize_broker_side(execution.side)
            if shares is None or shares <= 0 or price is None or side not in {"BUY", "SELL"}:
                raise TradingValidationError("Execution quantity, price or side is invalid")
            sides.add(side)
            values.append((shares, price))
        if len(sides) != 1:
            raise TradingValidationError("Execution sides are inconsistent")
        try:
            total = math.fsum(quantity for quantity, _ in values)
            weighted = math.fsum(quantity * price for quantity, price in values) / total
        except (OverflowError, ZeroDivisionError):
            raise TradingValidationError("Observed execution totals are invalid") from None
        if not math.isfinite(total) or not math.isfinite(weighted):
            raise TradingValidationError("Observed execution totals are invalid")
        contract_id, sec_type = next(iter(contracts))
        return ExecutionQualityResponse(
            instrument_type=(InstrumentType.STOCK if sec_type == "STK" else
                             InstrumentType.FOREX if sec_type in {"CASH", "FOREX"} else None),
            account=account, client_id=next(iter(clients)), perm_id=next(iter(perm_ids)),
            sec_type=sec_type, contract_id=contract_id, order_id=order_id, symbol=selected[0].contract.symbol,
            action=next(iter(sides)), fill_price=weighted, quality="unknown",
            observed_fill_count=len(values), observed_fill_quantity=total, execution_ids=sorted(seen_ids),
            notes=["Fill price is a quantity-weighted average of visible cached executions only; history may be incomplete.",
                   "No execution-time benchmark, order completion or commissions are established; quality and slippage are unavailable."],
        )

    async def get_recent_audit_events(self, limit: int = 50) -> list[AuditEventResponse]:
        events: list[AuditEventResponse] = []
        query = cast(
            ModelSelect,
            AuditEventRecord.select()
            .order_by(AuditEventRecord.created_at.desc())
            .limit(max(limit, 0)),
        )
        rows: list[AuditEventRecord] = list(query)
        for row in reversed(rows):
            try:
                payload = _json_object(row.payload_json)
                actor = cast(str | None, row.actor)
                requester = cast(str | None, row.requester)
                request_source = cast(str | None, row.request_source)
                agent_id = cast(str | None, row.agent_id)
                run_id = cast(str | None, row.run_id)
                strategy_id = cast(str | None, row.strategy_id)
                symbol = cast(str | None, row.symbol)
                order_id = cast(str | None, row.order_id)
                client_request_id = cast(str | None, row.client_request_id)
                approval_id = cast(str | None, row.approval_id)
                status = cast(str | None, row.status)
                policy_decision = cast(str | None, row.policy_decision)
                events.append(
                    AuditEventResponse(
                        event_id=str(row.event_id),
                        event_type=str(row.event_type),
                        created_at=cast(datetime, row.created_at).isoformat(),
                        actor=actor,
                        requester=requester,
                        request_source=request_source,
                        agent_id=agent_id,
                        run_id=run_id,
                        strategy_id=strategy_id,
                        symbol=symbol,
                        order_id=order_id,
                        client_request_id=client_request_id,
                        approval_id=approval_id,
                        status=status,
                        policy_decision=policy_decision,
                        payload=payload,
                    )
                )
            except Exception:
                continue
        return events

    async def get_audit_behavior_summary(
        self,
        *,
        limit: int = 500,
        breakdown_by: Literal["agent_id", "run_id", "strategy_id", "request_source"] | None = None,
    ) -> AuditBehaviorSummaryResponse:
        query = cast(
            ModelSelect,
            AuditEventRecord.select()
            .order_by(AuditEventRecord.created_at.desc())
            .limit(max(limit, 0)),
        )
        rows: list[AuditEventRecord] = list(query)

        event_type_counts: dict[str, int] = {}
        agent_ids: set[str] = set()
        run_ids: set[str] = set()
        strategy_ids: set[str] = set()
        unique_symbols: set[str] = set()
        breakdown_counts: dict[str, dict[str, object]] = {}

        total_events = 0
        submitted_orders = 0
        approvals_created = 0
        approvals_approved = 0
        approvals_rejected = 0
        policy_block_events = 0

        for row in rows:
            total_events += 1
            event_type = str(row.event_type)
            event_type_counts[event_type] = event_type_counts.get(event_type, 0) + 1

            symbol = cast(str | None, row.symbol)
            if symbol:
                unique_symbols.add(symbol)

            agent_id = cast(str | None, row.agent_id)
            if agent_id:
                agent_ids.add(agent_id)

            run_id = cast(str | None, row.run_id)
            if run_id:
                run_ids.add(run_id)

            strategy_id = cast(str | None, row.strategy_id)
            if strategy_id:
                strategy_ids.add(strategy_id)

            status = cast(str | None, row.status)
            policy_decision = cast(str | None, row.policy_decision)

            if event_type in {"order_submitted", "approval_submitted", "position_close_requested"}:
                submitted_orders += 1
            if event_type == "approval_created":
                approvals_created += 1
            if event_type == "approval_approved":
                approvals_approved += 1
            if event_type == "approval_rejected":
                approvals_rejected += 1
            if policy_decision == "blocked" or status == "blocked" or "blocked" in event_type:
                policy_block_events += 1

            if breakdown_by is None:
                continue

            raw_key = getattr(row, breakdown_by, None)
            key = str(raw_key) if raw_key not in (None, "") else "unattributed"
            bucket = breakdown_counts.setdefault(
                key,
                {
                    "total_events": 0,
                    "submitted_orders": 0,
                    "approvals_created": 0,
                    "approvals_approved": 0,
                    "approvals_rejected": 0,
                    "policy_block_events": 0,
                    "symbols": set(),
                },
            )
            bucket["total_events"] = int(bucket["total_events"]) + 1
            if event_type in {"order_submitted", "approval_submitted", "position_close_requested"}:
                bucket["submitted_orders"] = int(bucket["submitted_orders"]) + 1
            if event_type == "approval_created":
                bucket["approvals_created"] = int(bucket["approvals_created"]) + 1
            if event_type == "approval_approved":
                bucket["approvals_approved"] = int(bucket["approvals_approved"]) + 1
            if event_type == "approval_rejected":
                bucket["approvals_rejected"] = int(bucket["approvals_rejected"]) + 1
            if policy_decision == "blocked" or status == "blocked" or "blocked" in event_type:
                bucket["policy_block_events"] = int(bucket["policy_block_events"]) + 1
            if symbol:
                cast(set[str], bucket["symbols"]).add(symbol)

        breakdown: list[AuditBehaviorBreakdownItem] = []
        for key, bucket in sorted(
            breakdown_counts.items(),
            key=lambda item: int(item[1]["total_events"]),
            reverse=True,
        ):
            breakdown.append(
                AuditBehaviorBreakdownItem(
                    key=key,
                    total_events=int(bucket["total_events"]),
                    submitted_orders=int(bucket["submitted_orders"]),
                    approvals_created=int(bucket["approvals_created"]),
                    approvals_approved=int(bucket["approvals_approved"]),
                    approvals_rejected=int(bucket["approvals_rejected"]),
                    policy_block_events=int(bucket["policy_block_events"]),
                    unique_symbols=sorted(cast(set[str], bucket["symbols"])),
                )
            )

        top_event_types = dict(
            sorted(
                event_type_counts.items(),
                key=lambda item: item[1],
                reverse=True,
            )[:10]
        )

        return AuditBehaviorSummaryResponse(
            total_events=total_events,
            submitted_orders=submitted_orders,
            approvals_created=approvals_created,
            approvals_approved=approvals_approved,
            approvals_rejected=approvals_rejected,
            policy_block_events=policy_block_events,
            unique_agents=len(agent_ids),
            unique_runs=len(run_ids),
            unique_strategies=len(strategy_ids),
            unique_symbols=sorted(unique_symbols),
            top_event_types=top_event_types,
            breakdown_dimension=breakdown_by,
            breakdown=breakdown,
        )

    async def get_market_session_status(self, *, con_id: int | None = None,
                                        exchange: str | None = None) -> MarketSessionStatusResponse:
        now = datetime.now(UTC)
        if con_id is None and exchange is None:
            return MarketSessionStatusResponse(market="UNSPECIFIED", timezone=None, current_time=now.isoformat(),
                session="unknown", is_open=None)
        if (isinstance(con_id, bool) or not isinstance(con_id, int) or con_id <= 0
                or not isinstance(exchange, str) or not exchange.strip() or len(exchange.strip()) > 64):
            raise TradingValidationError("Provide a positive contract ID and exchange together")
        exchange = exchange.strip().upper()
        try:
            async with self._request_lock:
                await self._client.ensure_connected()
                generation = self._client._session_generation
                if type(generation) is not int or generation <= 0:
                    raise TradingValidationError("Broker session identity is unavailable during schedule lookup")
                details = await self._client.discover_contracts(ContractDiscoveryRequest(con_id=con_id, exchange=exchange))
                if not self._client.is_connected() or self._client._session_generation != generation:
                    raise TradingValidationError("Broker session changed during schedule lookup")
            matches = [item for item in details if item.contract is not None and item.contract.conId == con_id
                       and str(getattr(item.contract, "exchange", "") or "").upper() == exchange]
            if len(matches) != 1 or matches[0].contract.secType == "BAG":
                raise TradingValidationError("Contract schedule requires one unique non-combination contract")
            item = matches[0]
            timezone = str(getattr(item, "timeZoneId", "") or "")
            is_open = self._evaluate_broker_hours(getattr(item, "tradingHours", ""), timezone, now)
            liquid_open = self._evaluate_broker_hours(getattr(item, "liquidHours", ""), timezone, now)
            session = ("liquid" if is_open is True and liquid_open is True else
                       "non_liquid" if is_open is True and liquid_open is False else
                       "open" if is_open is True else "closed" if is_open is False else "unknown")
            return MarketSessionStatusResponse(market="BROKER_CONTRACT", timezone=timezone or None,
                current_time=now.isoformat(), session=session, is_open=is_open, liquid_open=liquid_open,
                contract_id=con_id, exchange=exchange, source="broker_schedule",
                next_session_transition=(transition.isoformat() if (transition := self._next_broker_transition(
                    getattr(item, "tradingHours", ""), timezone, now)) is not None else None))
        except TradingValidationError:
            raise
        except Exception:
            return MarketSessionStatusResponse(market="BROKER_CONTRACT", timezone=None,
                current_time=now.isoformat(), session="unknown", is_open=None,
                contract_id=con_id, exchange=exchange, source="unavailable")

    async def reconcile_broker_state(self) -> BrokerReconciliationResponse:
        async with self._request_lock:
            connected = self._client.is_connected()
            generation = getattr(self._client, '_session_generation', None)
            if connected and (type(generation) is not int or generation < 0):
                raise TradingValidationError('Broker session identity is unavailable for reconciliation')
            trades = await self._client.open_trades()
            positions = await self._client.positions()
            if (self._client.is_connected() != connected
                    or getattr(self._client, '_session_generation', None) != generation):
                raise TradingValidationError('Broker session changed during reconciliation observation')
        trade_rows: list[Trade] = trades
        position_rows: list[BrokerPosition] = positions
        broker_open_ids = {str(trade.order.orderId) for trade in trade_rows}
        active_statuses = {"PendingSubmit", "ApiPending", "PreSubmitted", "Submitted", "PendingCancel"}
        legacy_events: Counter[str] = Counter()
        latest_lifecycle_rows = self._reconciliation_lifecycle_rows(legacy_events=legacy_events)
        local_active = [row for row in latest_lifecycle_rows if row.latest_status in active_statuses]
        local_keys = []
        missing_fields = Counter()
        for row in local_active:
            try:
                payload = json.loads(row.payload_json)
                identity = (row.order_id, payload.get('broker_account'), payload.get('broker_client_id'),
                            payload.get('broker_perm_id'), payload.get('broker_contract_id'))
                key = scoped_order_identity(*identity)
                missing_fields.update(missing_identity_fields(*identity))
            except (ValueError, TypeError, AttributeError):
                key = None
                missing_fields.update(missing_identity_fields(row.order_id, None, None, None, None))
            local_keys.append(key)
        broker_keys = [scoped_order_identity(getattr(t.order, 'orderId', None), getattr(t.order, 'account', None),
                                      getattr(t.order, 'clientId', None), getattr(t.order, 'permId', None),
                                      (getattr(getattr(t, 'contract', None), 'conId', None)
                                       if getattr(getattr(t, 'contract', None), 'secType', None) != 'BAG' else None))
                       for t in trade_rows]
        local_counts, broker_counts = Counter(local_keys), Counter(broker_keys)
        matched = {key for key in local_keys if key is not None and local_counts[key] == 1
                   and broker_counts[key] == 1}
        unknown_broker_order_ids = sorted({str(t.order.orderId) for t, key in zip(trade_rows, broker_keys, strict=True)
                                           if key not in matched})
        unmatched_broker_rows = sum(key not in matched for key in broker_keys)
        unmatched_local_rows = sum(key not in matched for key in local_keys)
        def discrepancy_counts(keys):
            missing = ambiguous = absent = 0
            for key in keys:
                if key in matched:
                    continue
                if key is None:
                    missing += 1
                elif local_counts[key] > 1 or broker_counts[key] > 1:
                    ambiguous += 1
                else:
                    absent += 1
            return missing, ambiguous, absent

        local_missing, local_ambiguous, local_absent = discrepancy_counts(local_keys)
        broker_missing, broker_ambiguous, broker_absent = discrepancy_counts(broker_keys)
        # The broker observation can be incomplete and order IDs are not globally
        # unique across clients. Never mutate lifecycle history based on absence,
        # and retain discrepancies in the response for the operator.
        stale_local_active_order_ids = sorted({str(row.order_id) for row, key in zip(local_active, local_keys, strict=True)
                                               if key not in matched})

        # Symbols can collide across accounts, venues and products. Only a
        # recorded account and qualified contract identity can attribute a
        # position. BAG contract IDs are shared and cannot identify a combo.
        tracked_positions: set[tuple[str, int, str]] = set()
        for row in latest_lifecycle_rows:
            try:
                payload = json.loads(row.payload_json)
                account = payload.get("broker_account")
                con_id = payload.get("broker_contract_id")
                sec_type = payload.get("broker_sec_type") or payload.get("sec_type")
                if not sec_type:
                    # Submission responses identify supported instruments by
                    # instrument_type. Never infer a combination identity.
                    sec_type = {"stock": "STK", "forex": "CASH"}.get(payload.get("instrument_type"))
                if (isinstance(account, str) and account.strip() and type(con_id) is int
                        and con_id > 0 and isinstance(sec_type, str) and sec_type and sec_type != "BAG"):
                    tracked_positions.add((account, con_id, sec_type))
            except (ValueError, TypeError, AttributeError):
                continue
        unexpected_position_symbols = sorted({
            str(getattr(item.contract, "symbol", "") or "UNKNOWN")
            for item in position_rows if not math.isclose(float(item.position), 0.0)
            and (getattr(item, "account", None), getattr(item.contract, "conId", None),
                 getattr(item.contract, "secType", None)) not in tracked_positions
        })
        summary: list[str] = []
        if len(broker_open_ids) != len(trade_rows):
            summary.append("Broker order IDs collide across observations; local order matching is ambiguous")
        if unknown_broker_order_ids:
            summary.append(f"Broker has {unmatched_broker_rows} order row(s) without verified local identity matching")
        if stale_local_active_order_ids:
            summary.append(f"Local lifecycle has {unmatched_local_rows} active order row(s) without verified broker matching")
        if unexpected_position_symbols:
            summary.append(f"Broker has unexpected positions for symbols: {', '.join(unexpected_position_symbols)}")
        summary.append(
            "Observation is incomplete: order IDs are not globally unique and execution history, "
            "account scope and broker snapshot completeness have not been verified. "
            "This comparison cannot establish reconciliation or authorize trading."
        )
        return BrokerReconciliationResponse(
            connected=self._client.is_connected(),
            connected_mode=self._client.connected_mode,
            broker_open_order_count=len(trade_rows),
            broker_position_count=len([item for item in positions if not math.isclose(float(item.position), 0.0)]),
            unmatched_broker_order_row_count=unmatched_broker_rows,
            unmatched_local_active_row_count=unmatched_local_rows,
            local_identity_missing_count=local_missing,
            legacy_broker_missing_event_count=legacy_events['broker_missing'],
            local_missing_identity_fields=dict(sorted(missing_fields.items())),
            local_identity_ambiguous_count=local_ambiguous,
            local_identity_not_observed_count=local_absent,
            broker_identity_missing_count=broker_missing,
            broker_identity_ambiguous_count=broker_ambiguous,
            broker_identity_not_recorded_count=broker_absent,
            unknown_broker_order_ids=unknown_broker_order_ids,
            stale_local_active_order_ids=stale_local_active_order_ids,
            unexpected_position_symbols=unexpected_position_symbols,
            healthy=False,
            summary=summary,
        )


    async def get_order_status(self, order_id: str, *, requested_account: str | None = None,
                               client_id: int | None = None) -> OrderStatusResponse:
        if not re.fullmatch(r"[0-9]{1,10}", order_id):
            raise TradingValidationError("Order ID must be a numeric broker order ID")
        if client_id is not None and (isinstance(client_id, bool) or not isinstance(client_id, int) or client_id < 0):
            raise TradingValidationError("Client ID must be a non-negative integer")
        if requested_account is not None and not requested_account.strip():
            raise TradingValidationError("Account must not be blank")
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(item, str) or not item.strip() for item in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            if requested_account:
                if requested_account not in accounts:
                    raise TradingValidationError("Requested account is not available in the broker session")
                account = requested_account
            elif len(accounts) == 1 and accounts[0]:
                account = accounts[0]
            else:
                raise TradingValidationError("Select an account when the broker session does not expose exactly one")
            trades = await self._client.open_trades()
            fills = await self._client.fills()
            await self._verify_risk_session(generation, accounts, "Broker session changed while reading order status")

        matching_trades, matching_fills = [], []
        for row, target, identity, account_field in (
            *((trade, matching_trades, trade.order, "account") for trade in trades),
            *((fill, matching_fills, fill.execution, "acctNumber") for fill in fills),
        ):
            if str(getattr(identity, "orderId", "")) != order_id:
                continue
            row_account = getattr(identity, account_field, "")
            if not isinstance(row_account, str) or not row_account.strip():
                raise TradingValidationError("Matching broker record lacks account identity")
            if row_account != account:
                continue
            row_client = getattr(identity, "clientId", None)
            if isinstance(row_client, bool) or not isinstance(row_client, int) or row_client < 0:
                raise TradingValidationError("Matching broker record lacks a valid client ID")
            if client_id is None or row_client == client_id:
                target.append(row)

        identities = [row.order for row in matching_trades] + [row.execution for row in matching_fills]
        client_ids = {identity.clientId for identity in identities}
        perm_ids = {identity.permId for identity in identities
                    if isinstance(getattr(identity, "permId", None), int) and not isinstance(identity.permId, bool) and identity.permId > 0}
        contracts = {(getattr(row.contract, "conId", 0), str(getattr(row.contract, "secType", "") or "").upper())
                     for row in matching_trades + matching_fills}
        if any(not isinstance(con_id, int) or isinstance(con_id, bool) or con_id <= 0 or not sec_type
               for con_id, sec_type in contracts):
            raise TradingValidationError("Matching broker record lacks a valid contract identity")
        if len(client_ids) > 1 or len(perm_ids) > 1 or len(contracts) > 1 or len(matching_trades) > 1:
            raise TradingValidationError("Order ID is ambiguous; specify an account and API client or verify at the broker")
        if len(identities) > 1 and any(sec_type == 'BAG' for _, sec_type in contracts):
            raise TradingValidationError("Combination records cannot be correlated by shared contract ID")
        if matching_trades and matching_fills and any(
            isinstance(getattr(identity, 'permId', None), bool)
            or not isinstance(getattr(identity, 'permId', None), int) or identity.permId <= 0
            for identity in identities
        ):
            raise TradingValidationError("Open order and execution cannot be matched without permanent IDs")
        resolved_client = next(iter(client_ids)) if client_ids else client_id
        resolved_perm = next(iter(perm_ids)) if perm_ids else None
        common = {"order_id": order_id, "account": account, "client_id": resolved_client, "perm_id": resolved_perm}
        if matching_trades:
            trade = matching_trades[0]
            sec_type = str(getattr(trade.contract, "secType", "") or "").upper()
            return OrderStatusResponse(
                **common, instrument_type=(InstrumentType.STOCK if sec_type == "STK" else
                                           InstrumentType.FOREX if sec_type in {"CASH", "FOREX"} else None),
                sec_type=sec_type, contract_id=getattr(trade.contract, "conId", 0),
                status=str(trade.orderStatus.status), symbol=trade.contract.symbol, action=trade.order.action,
                order_type=trade.order.orderType, quantity=self._normalize_optional_float(trade.order.totalQuantity),
                limit_price=self._normalize_optional_float(getattr(trade.order, "lmtPrice", None)),
                stop_price=self._normalize_optional_float(getattr(trade.order, "auxPrice", None)),
                time_in_force=str(getattr(trade.order, "tif", "DAY")), source="broker_open_trade",
                message="Cached open-trade observation; broker visibility and final status are not established.",
            )
        if matching_fills:
            fill = matching_fills[-1]
            sec_type = str(getattr(fill.contract, "secType", "") or "").upper()
            return OrderStatusResponse(
                **common, instrument_type=(InstrumentType.STOCK if sec_type == "STK" else
                                           InstrumentType.FOREX if sec_type in {"CASH", "FOREX"} else None),
                sec_type=sec_type, contract_id=getattr(fill.contract, "conId", 0), status="UNKNOWN",
                symbol=fill.contract.symbol, action=self._normalize_broker_side(fill.execution.side),
                source="broker_fill", message="A cached execution was observed, but it does not establish final order status or total quantity.",
            )
        return OrderStatusResponse(**common, status="UNKNOWN", source="broker_lookup_miss",
            message="No matching order or execution is visible in this session; broker history may be incomplete.")

    async def qualify_symbol(
        self,
        *,
        symbol: str,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
    ) -> QualifiedStockContractResponse:
        response = await self.qualify_instrument(
            InstrumentContractSpec(
                instrument_type="stock",
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            )
        )
        return QualifiedStockContractResponse(**response.model_dump())

    async def qualify_instrument(
        self,
        spec: InstrumentContractSpec,
    ) -> QualifiedContractResponse:
        async with self._request_lock:
            contract = await self._client.qualify_contract(spec)
            return QualifiedContractResponse(
                instrument_type=spec.instrument_type,
                con_id=contract.conId,
                symbol=contract.symbol,
                exchange=contract.exchange,
                primary_exchange=getattr(contract, "primaryExchange", None),
                currency=contract.currency,
                local_symbol=getattr(contract, "localSymbol", None),
                trading_class=getattr(contract, "tradingClass", None),
            )

    async def get_stock_quote(
        self,
        *,
        symbol: str,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
    ) -> MarketQuoteResponse:
        return await self.get_market_quote(
            InstrumentContractSpec(
                instrument_type="stock",
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            )
        )

    def _instrument_cache_key(self, prefix: str, spec: InstrumentContractSpec) -> str:
        return (
            f"{prefix}:{spec.instrument_type}:{spec.symbol}:{spec.exchange}:"
            f"{spec.currency}:{spec.primary_exchange or '-'}"
        )

    @staticmethod
    def _parse_ib_hours_timestamp(raw: str, default_date: str, tz: ZoneInfo) -> datetime | None:
        token = raw.strip()
        if not token:
            return None
        if ":" in token:
            if not re.fullmatch(r"[0-9]{8}:[0-9]{4}", token):
                return None
            normalized = token.replace(":", "")
        else:
            if not re.fullmatch(r"[0-9]{4}", token):
                return None
            normalized = f"{default_date}{token}"
        if not re.fullmatch(r"[0-9]{12}", normalized):
            return None
        try:
            parsed = datetime.strptime(normalized, "%Y%m%d%H%M")
        except ValueError:
            return None
        candidates = [parsed.replace(tzinfo=tz, fold=fold) for fold in (0, 1)]
        valid = [value for value in candidates
                 if value.astimezone(UTC).astimezone(tz).replace(tzinfo=None) == parsed]
        if not valid or len({value.utcoffset() for value in valid}) != 1:
            return None
        return valid[0]

    @classmethod
    def _broker_hours_windows(cls, hours: str, timezone_name: str, now: datetime):
        # Broker metadata is untrusted. Reject oversized schedules rather than
        # interpreting a truncated calendar as complete.
        if (not isinstance(hours, str) or not hours or len(hours) > 16384
                or not isinstance(timezone_name, str) or not timezone_name or len(timezone_name) > 128
                or not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None):
            return None
        if timezone_name.upper() in {'EST', 'EDT', 'CST', 'CDT', 'MST', 'MDT', 'PST', 'PDT'}:
            return None
        try:
            timezone = ZoneInfo(timezone_name)
        except Exception:
            return None
        covered = set()
        windows = []
        segments = hours.split(';')
        if len(segments) > 64:
            return None
        for segment in segments:
            if not segment or ':' not in segment:
                return None
            day, ranges = segment.split(':', 1)
            if not re.fullmatch(r'[0-9]{8}', day):
                return None
            try:
                date = datetime.strptime(day, '%Y%m%d').date()
            except ValueError:
                return None
            if date in covered:
                return None
            covered.add(date)
            if ranges == 'CLOSED':
                continue
            ranges_list = ranges.split(',')
            if len(ranges_list) > 32 or len(windows) + len(ranges_list) > 512:
                return None
            for window in ranges_list:
                if window.count('-') != 1:
                    return None
                start, end = window.split('-', 1)
                start_at = cls._parse_ib_hours_timestamp(start, day, timezone)
                end_at = cls._parse_ib_hours_timestamp(end, day, timezone)
                if start_at is None or end_at is None or start_at.astimezone(UTC) >= end_at.astimezone(UTC):
                    return None
                # A segment describes its own local date. Explicit overnight
                # ends may fall on the next date, but unrelated dates cannot
                # establish coverage for this segment.
                if (start_at.date() != date or end_at.date() not in (date, date + timedelta(days=1))
                        or end_at.astimezone(UTC) - start_at.astimezone(UTC) > timedelta(hours=26)):
                    return None
                windows.append((start_at.astimezone(UTC), end_at.astimezone(UTC)))
        return covered, windows, now.astimezone(timezone).date()

    @classmethod
    def _evaluate_broker_hours(cls, hours: str, timezone_name: str, now: datetime) -> bool | None:
        parsed = cls._broker_hours_windows(hours, timezone_name, now)
        if parsed is None:
            return None
        covered, windows, local_date = parsed
        instant = now.astimezone(UTC)
        if any(start <= instant < end for start, end in windows):
            return True
        if {local_date, local_date - timedelta(days=1)} <= covered:
            return False
        return None

    @classmethod
    def _next_broker_transition(cls, hours: str, timezone_name: str, now: datetime) -> datetime | None:
        parsed = cls._broker_hours_windows(hours, timezone_name, now)
        if parsed is None:
            return None
        covered, windows, local_date = parsed
        if not {local_date, local_date - timedelta(days=1)} <= covered:
            return None
        # Merge touching and overlapping intervals so their boundaries do not
        # falsely appear as a market close or reopen.
        merged = []
        for start, end in sorted(windows):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        instant = now.astimezone(UTC)
        boundaries = sorted(point for window in merged for point in window if point > instant)
        for point in boundaries:
            # Require continuous date coverage through the transition and the
            # previous day for overnight sessions.
            zone = ZoneInfo(timezone_name)
            end_date = point.astimezone(zone).date()
            day = local_date - timedelta(days=1)
            while day <= end_date and day in covered:
                day += timedelta(days=1)
            if day > end_date:
                return point
            return None
        return None

    def _contract_is_open_now(self, details: "ContractDetails") -> bool | None:
        hours_blob = getattr(details, "liquidHours", None) or getattr(details, "tradingHours", None)
        return self._evaluate_broker_hours(hours_blob, getattr(details, "timeZoneId", ""), datetime.now(UTC))

    async def _instrument_closed_note(self, spec: InstrumentContractSpec) -> str | None:
        try:
            contract = await self._client.qualify_contract(spec)
            details = await self._client.contract_details(contract)
        except Exception:
            return None

        if details is None:
            return None

        is_open = self._contract_is_open_now(details)
        if is_open is not False:
            return None

        venue = (
            getattr(details, "marketName", None)
            or getattr(contract, "primaryExchange", None)
            or getattr(contract, "exchange", None)
            or spec.exchange
        )
        return f"{venue} is currently closed per IB trading hours"

    @property
    def quote_request_timeout_seconds(self) -> float:
        # Qualification plus one live and up to three delayed observations,
        # including the delayed retry backoff, all share one bounded deadline.
        return (max(0.0, self._settings.ib_connect_timeout_seconds)
                + max(0.0, self._settings.ib_request_timeout_seconds)
                + 4 * self._settings.ib_market_data_timeout_seconds + 3.0)

    @property
    def quote_total_timeout_seconds(self) -> float:
        # Include the optional venue lookup and a small response margin.
        return self.quote_request_timeout_seconds + self._settings.ib_market_data_timeout_seconds + 3.0

    async def _quote_session_generation(self) -> int:
        async with self._request_lock:
            await self._client.ensure_connected()
            if not self._client.is_connected():
                raise TradingValidationError("Broker session unavailable for market quote")
            return self._client._session_generation

    def _assert_quote_session(self, generation: int) -> None:
        if not self._client.is_connected() or self._client._session_generation != generation:
            raise TradingValidationError("Broker session changed during market quote observation")

    async def get_market_quote(
        self,
        spec: InstrumentContractSpec,
    ) -> MarketQuoteResponse:
        generation = await self._quote_session_generation()
        cache_key = self._instrument_cache_key("market_quote", spec) + f":session={generation}"
        async def factory() -> MarketQuoteResponse:
            async with self._request_lock:
                self._assert_quote_session(generation)
                self._logger.info(
                    "Starting market quote symbol=%s exchange=%s primary_exchange=%s cache_key=%s",
                    spec.symbol,
                    spec.exchange,
                    spec.primary_exchange,
                    cache_key,
                )
                try:
                    closed_note = await asyncio.wait_for(
                        self._instrument_closed_note(spec),
                        timeout=self._settings.ib_market_data_timeout_seconds + 1.0,
                    )
                except asyncio.TimeoutError:
                    closed_note = None
                    self._logger.warning("Venue-hours lookup timed out for symbol=%s", spec.symbol)
                self._assert_quote_session(generation)
                try:
                    quote = await asyncio.wait_for(
                        self._client.market_quote(spec),
                        timeout=self.quote_request_timeout_seconds,
                    )
                    self._assert_quote_session(generation)
                except asyncio.TimeoutError:
                    self._logger.warning(
                        "Market quote wrapper timed out symbol=%s exchange=%s primary_exchange=%s",
                        spec.symbol,
                        spec.exchange,
                        spec.primary_exchange,
                    )
                    return MarketQuoteResponse(
                        instrument_type=spec.instrument_type,
                        symbol=spec.symbol,
                        exchange=spec.exchange,
                        currency=spec.currency,
                        data_mode="unavailable",
                        quote_available=False,
                        availability_note=self._merge_availability_notes(
                            "Timed out waiting for market data from IB Gateway; "
                            "session may be disconnected or not entitled",
                            closed_note,
                        ),
                    )
                except ValueError as exc:
                    self._logger.warning(
                        "Market quote unavailable symbol=%s exchange=%s primary_exchange=%s detail=%s",
                        spec.symbol,
                        spec.exchange,
                        spec.primary_exchange,
                        exc,
                    )
                    return MarketQuoteResponse(
                        instrument_type=spec.instrument_type,
                        symbol=spec.symbol,
                        exchange=spec.exchange,
                        currency=spec.currency,
                        data_mode="unavailable",
                        quote_available=False,
                        availability_note=self._merge_availability_notes(str(exc), closed_note),
                    )

                self._logger.info(
                    "Completed market quote symbol=%s exchange=%s primary_exchange=%s data_mode=%s bid=%s ask=%s last=%s close=%s",
                    spec.symbol,
                    spec.exchange,
                    spec.primary_exchange,
                    quote["data_mode"],
                    quote["ticker"].bid,
                    quote["ticker"].ask,
                    quote["ticker"].last,
                    quote["ticker"].close,
                )
                bid = self._normalize_positive_price(quote["ticker"].bid)
                ask = self._normalize_positive_price(quote["ticker"].ask)
                last = self._normalize_positive_price(quote["ticker"].last)
                close = self._normalize_positive_price(quote["ticker"].close)
                availability_note = closed_note if quote["data_mode"] != "live" else None
                if bid is None or ask is None:
                    availability_note = self._merge_availability_notes(
                        availability_note,
                        "Bid/ask market is incomplete; last or close data do not establish two-sided pricing",
                    )
                return MarketQuoteResponse(
                    instrument_type=spec.instrument_type,
                    symbol=spec.symbol,
                    con_id=getattr(getattr(quote["ticker"], "contract", None), "conId", None) or None,
                    exchange=spec.exchange,
                    currency=spec.currency,
                    data_mode=str(quote["data_mode"]),
                    quote_available=True,
                    has_two_sided_market=bid is not None and ask is not None,
                    availability_note=availability_note,
                    bid_received_at=self._ticker_side_received_at(quote["ticker"], "bid"),
                    ask_received_at=self._ticker_side_received_at(quote["ticker"], "ask"),
                    bid=bid,
                    ask=ask,
                    last=last,
                    close=close,
                )

        result = cast(MarketQuoteResponse, await self._cached_read(cache_key, 3.0, factory))
        self._assert_quote_session(generation)
        return result

    def _ticker_side_received_at(self, ticker: object, side: str) -> datetime | None:
        # A ticker can mutate after an event; do not attach an earlier timestamp
        # to a different current price.
        price = getattr(ticker, side, None)
        receipt = getattr(self._client, "ticker_side_receipt", None)
        if callable(receipt):
            stamp, observed = receipt(ticker, side)
        else:
            observed = getattr(ticker, f"_etrader_{side}_received_price", None)
            stamp = getattr(ticker, f"_etrader_{side}_received_at", None)
        return stamp if isinstance(stamp, datetime) and price is not None and price == observed else None

    @staticmethod
    def _merge_availability_notes(primary: str | None, secondary: str | None) -> str | None:
        notes = [note for note in (primary, secondary) if note]
        if not notes:
            return None
        if len(notes) == 1:
            return notes[0]
        return " | ".join(notes)

    async def get_market_snapshot(
        self,
        *,
        symbol: str,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
    ) -> MarketSnapshotResponse:
        return await self.get_instrument_snapshot(
            InstrumentContractSpec(
                instrument_type="stock",
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            )
        )

    async def get_instrument_snapshot(
        self,
        spec: InstrumentContractSpec,
    ) -> MarketSnapshotResponse:
        generation = await self._quote_session_generation()
        cache_key = self._instrument_cache_key("market_snapshot", spec) + f":session={generation}"
        async def factory() -> MarketSnapshotResponse:
            quote = await self.get_market_quote(spec)
            self._assert_quote_session(generation)
            bid = quote.bid
            ask = quote.ask
            last = quote.last
            close = quote.close
            mid_price = self._mid_price(bid, ask)
            spread = ask - bid if bid is not None and ask is not None else None
            spread_bps = (spread / mid_price) * 10000 if spread is not None and mid_price not in (None, 0) else None
            reference_price = last if last is not None else mid_price
            day_change = reference_price - close if reference_price is not None and close is not None else None
            day_change_percent = (day_change / close) * 100 if day_change is not None and close not in (None, 0) else None
            return MarketSnapshotResponse(
                instrument_type=spec.instrument_type,
                symbol=spec.symbol,
                con_id=quote.con_id,
                exchange=spec.exchange,
                currency=spec.currency,
                primary_exchange=spec.primary_exchange,
                data_mode=quote.data_mode,
                quote_available=quote.quote_available,
                availability_note=quote.availability_note,
                bid_received_at=quote.bid_received_at,
                ask_received_at=quote.ask_received_at,
                bid=bid,
                ask=ask,
                last=last,
                close=close,
                mid_price=mid_price,
                spread=spread,
                spread_bps=spread_bps,
                day_change=day_change,
                day_change_percent=day_change_percent,
                has_two_sided_market=bid is not None and ask is not None and ask >= bid,
                quote_quality=self._quote_quality(
                    data_mode=quote.data_mode,
                    bid=bid,
                    ask=ask,
                    spread_bps=spread_bps,
                    last=last,
                ),
            )

        result = cast(MarketSnapshotResponse, await self._cached_read(cache_key, 3.0, factory))
        self._assert_quote_session(generation)
        return result

    @property
    def single_broker_request_timeout_seconds(self) -> float:
        connect = max(0.0, self._settings.ib_connect_timeout_seconds)
        request = max(0.0, self._settings.ib_request_timeout_seconds)
        return connect + request + 1.0

    @property
    def historical_request_timeout_seconds(self) -> float:
        # Qualification and up to two broker history requests share a bound.
        return (max(0.0, self._settings.ib_connect_timeout_seconds)
                + 3 * max(0.0, self._settings.ib_request_timeout_seconds) + 3.0)

    def historical_total_timeout_seconds(self, requests: int) -> float:
        return self.historical_request_timeout_seconds * requests + 3.0

    def combo_quote_total_timeout_seconds(self, legs: int) -> float:
        # Resolve each explicit leg sequentially, then allow live/delayed BAG
        # quotes and live/delayed independent quotes for every explicit leg.
        connect = max(0.0, self._settings.ib_connect_timeout_seconds)
        request = max(0.0, self._settings.ib_request_timeout_seconds)
        market_data = max(0.0, self._settings.ib_market_data_timeout_seconds)
        return connect + legs * (connect + request) + (2 + 2 * legs) * market_data + 3.0

    async def _historical_session_generation(self) -> int:
        async with self._request_lock:
            await self._client.ensure_connected()
            if not self._client.is_connected():
                raise TradingValidationError("Broker session unavailable for historical data")
            return self._client._session_generation

    def _assert_historical_session(self, generation: int) -> None:
        if not self._client.is_connected() or self._client._session_generation != generation:
            raise TradingValidationError("Broker session changed during historical data observation")

    async def get_historical_bars(
        self,
        spec: InstrumentContractSpec,
        *,
        timeframe: str,
        duration: str,
        what_to_show: str = "TRADES",
        use_rth: bool = True,
    ) -> HistoricalBarsResponse:
        generation = await self._historical_session_generation()
        cache_key = self._instrument_cache_key(
            "historical_bars",
            InstrumentContractSpec(
                instrument_type=spec.instrument_type,
                symbol=spec.symbol,
                exchange=f"{spec.exchange}:{timeframe}:{duration}:{what_to_show}:{int(use_rth)}",
                currency=spec.currency,
                primary_exchange=spec.primary_exchange,
            ),
        ) + f':session={generation}'

        async def factory() -> HistoricalBarsResponse:
            async with self._request_lock:
                self._assert_historical_session(generation)
                bars = await asyncio.wait_for(
                    self._client.historical_bars(
                        spec,
                        timeframe=timeframe,
                        duration=duration,
                        what_to_show=what_to_show,
                        use_rth=use_rth,
                    ),
                    timeout=self.historical_request_timeout_seconds,
                )
                self._assert_historical_session(generation)

            normalized_bars = [self._normalize_historical_bar(bar) for bar in bars]
            return HistoricalBarsResponse(
                instrument_type=spec.instrument_type,
                symbol=spec.symbol,
                exchange=spec.exchange,
                currency=spec.currency,
                primary_exchange=spec.primary_exchange,
                data_mode="historical",
                timeframe=timeframe,
                duration=duration,
                what_to_show=what_to_show,
                use_rth=use_rth,
                bar_count=len(normalized_bars),
                bars=normalized_bars,
            )

        result = cast(HistoricalBarsResponse, await self._cached_read(cache_key, 15.0, factory))
        self._assert_historical_session(generation)
        return result

    async def get_multi_timeframe_bars(
        self,
        spec: InstrumentContractSpec,
        *,
        what_to_show: str = "TRADES",
        use_rth: bool = True,
    ) -> MultiTimeframeBarsResponse:
        generation = await self._historical_session_generation()
        frame_specs = {
            "1m": ("1 min", "1 D"),
            "5m": ("5 mins", "2 D"),
            "15m": ("15 mins", "5 D"),
            "1d": ("1 day", "3 M"),
        }
        frames: dict[str, HistoricalBarsResponse] = {}
        for label, (timeframe, duration) in frame_specs.items():
            frames[label] = await self.get_historical_bars(
                spec,
                timeframe=timeframe,
                duration=duration,
                what_to_show=what_to_show,
                use_rth=use_rth,
            )
            self._assert_historical_session(generation)

        return MultiTimeframeBarsResponse(
            instrument_type=spec.instrument_type,
            symbol=spec.symbol,
            exchange=spec.exchange,
            currency=spec.currency,
            primary_exchange=spec.primary_exchange,
            data_mode="historical",
            what_to_show=what_to_show,
            use_rth=use_rth,
            frames=frames,
        )

    async def get_level_map(
        self,
        spec: InstrumentContractSpec,
        *,
        intraday_timeframe: str = "5 mins",
        intraday_duration: str = "1 D",
        daily_duration: str = "10 D",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
    ) -> LevelMapResponse:
        generation = await self._historical_session_generation()
        cache_key = self._instrument_cache_key(
            "level_map",
            InstrumentContractSpec(
                instrument_type=spec.instrument_type,
                symbol=spec.symbol,
                exchange=(
                    f"{spec.exchange}:{intraday_timeframe}:{intraday_duration}:{daily_duration}:"
                    f"{what_to_show}:{int(use_rth)}"
                ),
                currency=spec.currency,
                primary_exchange=spec.primary_exchange,
            ),
        ) + f':session={generation}'

        async def factory() -> LevelMapResponse:
            intraday = await self.get_historical_bars(
                spec,
                timeframe=intraday_timeframe,
                duration=intraday_duration,
                what_to_show=what_to_show,
                use_rth=use_rth,
            )
            self._assert_historical_session(generation)
            daily = await self.get_historical_bars(
                spec,
                timeframe="1 day",
                duration=daily_duration,
                what_to_show=what_to_show,
                use_rth=use_rth,
            )
            self._assert_historical_session(generation)

            intraday_bars = intraday.bars
            daily_bars = daily.bars
            intraday_ordered = self._historical_bars_ordered(intraday_bars)
            daily_ordered = self._historical_bars_ordered(daily_bars)
            current_bar = intraday_bars[-1] if intraday_bars and intraday_ordered else None
            prior_daily_bar = daily_bars[-2] if len(daily_bars) >= 2 and daily_ordered else None
            rolling_window = daily_bars[-5:] if daily_bars else []
            range_average = (self._volume_weighted_average_price(intraday_bars)
                             if what_to_show.upper() == 'TRADES' else None)

            return LevelMapResponse(
                instrument_type=spec.instrument_type,
                symbol=spec.symbol,
                exchange=spec.exchange,
                currency=spec.currency,
                primary_exchange=spec.primary_exchange,
                data_mode="historical",
                intraday_timeframe=intraday_timeframe,
                intraday_duration=intraday_duration,
                daily_duration=daily_duration,
                what_to_show=what_to_show,
                use_rth=use_rth,
                range_first_open=intraday_bars[0].open if intraday_bars and intraday_ordered else None,
                range_high=max((bar.high for bar in intraday_bars), default=None),
                range_low=min((bar.low for bar in intraday_bars), default=None),
                last_historical_bar_close=current_bar.close if current_bar else None,
                last_historical_bar_time=current_bar.time if current_bar else None,
                previous_daily_bar_close=prior_daily_bar.close if prior_daily_bar else None,
                previous_daily_bar_high=prior_daily_bar.high if prior_daily_bar else None,
                previous_daily_bar_low=prior_daily_bar.low if prior_daily_bar else None,
                last_five_daily_bars_high=max((bar.high for bar in rolling_window), default=None) if daily_ordered else None,
                last_five_daily_bars_low=min((bar.low for bar in rolling_window), default=None) if daily_ordered else None,
                range_volume_weighted_average=range_average,
                intraday_bar_count=len(intraday_bars),
                daily_bar_count=len(daily_bars),
            )

        result = cast(LevelMapResponse, await self._cached_read(cache_key, 10.0, factory))
        self._assert_historical_session(generation)
        return result

    async def _capture_risk_accounts(self) -> tuple[int, list[str]]:
        """Read managed accounts without crossing broker-session generations."""
        if not self._client.is_connected():
            ensure_connected = getattr(self._client, "ensure_connected", None)
            if callable(ensure_connected):
                await ensure_connected()
        if not self._client.is_connected():
            raise TradingValidationError("Broker session is unavailable before account verification")
        generation = getattr(self._client, "_session_generation", None)
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise TradingValidationError("Broker session generation is unavailable before account verification")
        accounts = list(await self._client.managed_accounts())
        if (not self._client.is_connected()
                or getattr(self._client, "_session_generation", None) != generation):
            raise TradingValidationError("Broker session changed during managed-account verification")
        return generation, accounts

    async def _verify_risk_session(self, generation: int, accounts: list[str], message: str) -> None:
        if not self._client.is_connected() or self._client._session_generation != generation:
            raise TradingValidationError(message)
        accounts_after = list(await self._client.managed_accounts())
        if (not self._client.is_connected() or self._client._session_generation != generation
                or accounts_after != accounts):
            raise TradingValidationError(message)

    async def get_account_risk_snapshot(self) -> AccountRiskSnapshotResponse:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(account, str) or not account.strip() for account in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            # Do not use the shared ib_async cache for this risk snapshot. A
            # completed request is still not proof that broker valuations are
            # current or complete, and multi-account selection is unsupported.
            summary, summary_observed_at = (await self._client.observe_account_summary(account=accounts[0])
                                            if len(accounts) == 1 else ([], None))
            if len(accounts) == 1 and (not isinstance(summary_observed_at, datetime)
                    or summary_observed_at.tzinfo is None or summary_observed_at.utcoffset() is None):
                raise TradingValidationError("Account summary observation time is invalid")
            positions = await self._client.positions()
            trades = await self._client.open_trades()
            await self._verify_risk_session(generation, accounts, "Broker session changed during account risk observation")

        account = accounts[0] if len(accounts) == 1 and self._preferred_account(summary) == accounts[0] else None
        base_currency = self._account_base_currency(summary, account)
        profile = self._policy_profile()

        return AccountRiskSnapshotResponse(
            account=account,
            summary_source="request_scoped" if summary_observed_at is not None else "unavailable",
            summary_observed_at=summary_observed_at,
            broker_value_freshness_verified=False,
            base_currency=base_currency,
            net_liquidation=self._base_currency_amount(summary, "NetLiquidation", account, base_currency),
            available_funds=self._base_currency_amount(summary, "AvailableFunds", account, base_currency),
            buying_power=self._base_currency_amount(summary, "BuyingPower", account, base_currency),
            total_cash_value=self._base_currency_amount(summary, "TotalCashValue", account, base_currency),
            gross_position_value=self._base_currency_amount(summary, "GrossPositionValue", account, base_currency),
            cushion=self._summary_float(summary, "Cushion", account=account, currency="") if account else None,
            position_count=(sum(item.account == account for item in positions)
                            if account and all(isinstance(getattr(item, 'account', None), str) and item.account.strip() for item in positions) else None),
            open_order_count=(sum(item.order.account == account for item in trades)
                              if account and all(isinstance(getattr(getattr(item, 'order', None), 'account', None), str) and item.order.account.strip() for item in trades) else None),
            connected_mode=self._client.connected_mode,
            max_order_quantity=self._settings.max_order_quantity,
            paper_order_submission_enabled=self._paper_submission_binding_ready(),
            paper_order_submission_configured=self._settings.allow_paper_orders,
            policy_mode=profile.name,
        )

    async def get_portfolio_risk_snapshot(self) -> PortfolioRiskSnapshotResponse:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(account, str) or not account.strip() for account in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            positions = await self._client.positions()
            summary, summary_observed_at = (await self._client.observe_account_summary(account=accounts[0])
                                            if len(accounts) == 1 else ([], None))
            if len(accounts) == 1 and (not isinstance(summary_observed_at, datetime)
                    or summary_observed_at.tzinfo is None or summary_observed_at.utcoffset() is None):
                raise TradingValidationError("Account summary observation time is invalid")
            portfolio = await self._client.portfolio()
            await self._verify_risk_session(generation, accounts, "Broker session changed during portfolio risk observation")

        account = accounts[0] if len(accounts) == 1 and self._preferred_account(summary) == accounts[0] else None
        base_currency = self._account_base_currency(summary, account)
        net_liquidation = self._base_currency_amount(summary, "NetLiquidation", account, base_currency)
        warnings: list[str] = []
        if account is None:
            warnings.append("Account is unavailable; portfolio valuation cannot be determined.")
        if base_currency is None:
            warnings.append("Account base currency is unavailable.")
        if net_liquidation is None or net_liquidation <= 0:
            warnings.append("Positive base-currency net liquidation is unavailable.")
        items: list[PortfolioRiskItem] = []
        largest_position_symbol: str | None = None
        largest_position_notional: float | None = None
        total_gross_notional = 0.0

        def risk_number(value):
            # bool is a subclass of int, but it is not a broker quantity or valuation.
            return None if isinstance(value, bool) else self._normalize_optional_float(value)

        def contract_number(value):
            # IB represents multiplier as text in Contract objects; bound and
            # validate that metadata before using it in an advisory calculation.
            if isinstance(value, bool) or (isinstance(value, str) and (not value.strip() or len(value) > 64)):
                return None
            try:
                number = Decimal(str(value))
                if not number.is_finite() or number.copy_abs() >= Decimal('1e100'):
                    return None
                result = float(number)
            except (InvalidOperation, TypeError, ValueError, OverflowError):
                return None
            return result if math.isfinite(result) else None

        # CFD cash flows depend on the underlying product. Ask IBKR for the
        # exact CFD details before using a price mark in gross exposure. FX
        # CFDs are intentionally excluded because their cash flow is in the
        # pair's quote currency, not the contract currency.
        cfd_underlying_types: dict[int, str | None] = {}
        cfd_positions = [position for position in positions
                         if position.account == account
                         and str(getattr(position.contract, 'secType', '') or '').upper() == 'CFD'
                         and risk_number(position.position) not in (None, 0)]
        cfd_deadline = asyncio.get_running_loop().time() + self._settings.ib_request_timeout_seconds
        for position in cfd_positions[:32]:
            contract_id = getattr(position.contract, 'conId', None)
            if type(contract_id) is not int or not 0 < contract_id < 2147483647:
                continue
            remaining = cfd_deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                warnings.append("CFD metadata observation timed out; some gross exposure is unavailable.")
                break
            try:
                details = await asyncio.wait_for(
                    self._client.contract_details(position.contract), timeout=remaining,
                )
                await self._verify_risk_session(
                    generation, accounts, "Broker session changed during CFD metadata observation",
                )
                details_contract = getattr(details, 'contract', None)
                underlying_type = str(getattr(details, 'underSecType', '') or '').upper()
                if (details_contract is not None
                        and getattr(details_contract, 'conId', None) == contract_id
                        and str(getattr(details_contract, 'secType', '') or '').upper() == 'CFD'
                        and getattr(details_contract, 'currency', None) == getattr(position.contract, 'currency', None)
                        and underlying_type):
                    cfd_underlying_types[contract_id] = underlying_type
                else:
                    cfd_underlying_types[contract_id] = None
                    warnings.append("Broker did not return matching CFD underlying metadata.")
            except TimeoutError:
                cfd_underlying_types[contract_id] = None
                warnings.append("CFD metadata observation timed out; some gross exposure is unavailable.")
                break
            except (TradingConnectionError, TradingValidationError):
                await self._verify_risk_session(
                    generation, accounts, "Broker session changed during CFD metadata observation",
                )
                cfd_underlying_types[contract_id] = None
                warnings.append("Broker CFD underlying metadata is unavailable.")
            except Exception:
                await self._verify_risk_session(
                    generation, accounts, "Broker session changed during CFD metadata observation",
                )
                cfd_underlying_types[contract_id] = None
                warnings.append("Broker CFD underlying metadata is unavailable.")
        if len(cfd_positions) > 32:
            warnings.append("CFD metadata observation limit exceeded; some gross exposure is unavailable.")

        # IBKR TWS represents event contracts as OPT or FOP. The SDK also
        # exposes EVENT/EC aliases; if one appears in a broker position, inspect
        # it conservatively and require matching details before any event risk
        # estimate. Missing, excess, or ambiguous details must not fall back to
        # generic long-mark or strike-based estimates.
        option_positions = []
        for position in positions:
            quantity = risk_number(getattr(position, 'position', None))
            if (position.account == account and quantity not in (None, 0)
                    and str(getattr(position.contract, 'secType', '') or '').upper() in {'OPT', 'FOP', 'EC', 'EVENT'}):
                option_positions.append(position)
        option_contract_metadata: dict[int, str | None] = {}
        option_event_contexts: dict[int, EventContractQuoteContext | None] = {}
        option_details_deadline = asyncio.get_running_loop().time() + self._settings.ib_request_timeout_seconds
        seen_option_contract_ids: set[int] = set()
        for position in option_positions:
            contract_id = getattr(position.contract, 'conId', None)
            if type(contract_id) is not int or not 0 < contract_id < 2147483647:
                continue
            if contract_id in seen_option_contract_ids:
                continue
            seen_option_contract_ids.add(contract_id)
            if len(option_contract_metadata) >= 32:
                break
            remaining = option_details_deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                warnings.append("Option metadata observation timed out; affected payoff scenarios are unavailable.")
                break
            try:
                details = await asyncio.wait_for(
                    self._client.contract_details(position.contract), timeout=remaining,
                )
                await self._verify_risk_session(
                    generation, accounts, "Broker session changed during option metadata observation",
                )
                details_contract = getattr(details, 'contract', None)
                details_strike = contract_number(getattr(details_contract, 'strike', None))
                position_strike = contract_number(getattr(position.contract, 'strike', None))
                position_sec_type = str(getattr(position.contract, 'secType', '') or '').upper()
                metadata_values = [getattr(details, field, None) for field in
                                  ('eventContract1', 'eventContractDescription1', 'eventContractDescription2')]
                identity_matches = (
                    details_contract is not None
                    and type(getattr(details_contract, 'conId', None)) is int
                    and details_contract.conId == contract_id
                    and str(getattr(details_contract, 'secType', '') or '').upper() == position_sec_type
                    and getattr(details_contract, 'currency', None) == getattr(position.contract, 'currency', None)
                    and str(getattr(details_contract, 'right', '') or '').strip().upper()
                        == str(getattr(position.contract, 'right', '') or '').strip().upper()
                    and details_strike is not None and position_strike is not None
                    and details_strike == position_strike
                    and str(getattr(details_contract, 'multiplier', '') or '')
                        == str(getattr(position.contract, 'multiplier', '') or '')
                )
                valid_metadata = all(isinstance(value, str) and len(value) <= 2048 for value in metadata_values)
                if identity_matches and valid_metadata:
                    event_context = event_contract_quote_context(details_contract, details)
                    option_contract_metadata[contract_id] = 'event' if event_context is not None else 'standard'
                    option_event_contexts[contract_id] = event_context
                else:
                    option_contract_metadata[contract_id] = None
                    option_event_contexts[contract_id] = None
                    warnings.append("Broker option metadata did not confirm exact contract identity and event classification.")
            except TimeoutError:
                option_contract_metadata[contract_id] = None
                option_event_contexts[contract_id] = None
                warnings.append("Option metadata observation timed out; affected payoff scenarios are unavailable.")
                break
            except (TradingConnectionError, TradingValidationError):
                await self._verify_risk_session(
                    generation, accounts, "Broker session changed during option metadata observation",
                )
                option_contract_metadata[contract_id] = None
                option_event_contexts[contract_id] = None
                warnings.append("Broker option metadata is unavailable; affected payoff scenarios are unavailable.")
            except Exception:
                await self._verify_risk_session(
                    generation, accounts, "Broker session changed during option metadata observation",
                )
                option_contract_metadata[contract_id] = None
                option_event_contexts[contract_id] = None
                warnings.append("Broker option metadata is unavailable; affected payoff scenarios are unavailable.")
        if len(seen_option_contract_ids) > 32:
            warnings.append("Option metadata observation limit exceeded; some payoff scenarios are unavailable.")

        # Cached account-summary ExchangeRate rows do not prove source freshness.
        # Use one live, account-bound Paper observation per supported asset currency; a
        # missing quote leaves this advisory snapshot incomplete, with no cache
        # or delayed-data fallback.
        fx_observations: dict[str, FxQuoteObservation | None] = {}
        if account is not None and base_currency is not None:
            for position in positions:
                position_sec_type = str(getattr(position.contract, 'secType', '') or '').upper()
                position_contract_id = getattr(position.contract, 'conId', None)
                cfd_underlying_type = (cfd_underlying_types.get(position_contract_id)
                                       if position_sec_type == 'CFD' else None)
                if (position.account != account
                        or (position_sec_type not in {'STK', 'IND', 'CRYPTO', 'FUND', 'BOND', 'CMDTY'}
                            and cfd_underlying_type not in {'STK', 'IND', 'FUT', 'CMDTY'})):
                    continue
                if risk_number(position.position) in (None, 0):
                    continue
                currency = getattr(position.contract, 'currency', None)
                if not isinstance(currency, str) or currency == base_currency or currency in fx_observations:
                    continue
                try:
                    observation = await observe_fx_quote(
                        self._client, account=account, from_currency=currency, to_currency=base_currency,
                    )
                    if observation.session_generation != generation:
                        raise TradingValidationError("Broker session changed during portfolio FX observation")
                    await self._verify_risk_session(
                        generation, accounts, "Broker session changed during portfolio FX observation",
                    )
                    fx_observations[currency] = observation
                except TradingValidationError:
                    # Preserve session-change failures as failures; quote/data
                    # failures with a stable session only make valuation partial.
                    await self._verify_risk_session(
                        generation, accounts, "Broker session changed during portfolio FX observation",
                    )
                    fx_observations[currency] = None
                    warnings.append("A live account-bound Paper FX quote is unavailable for a supported stock, index, crypto, mutual fund, bond, spot commodity, or non-FX CFD position.")

        # Neither broker collection alone proves that the other is complete.
        # Detect unmatched and ambiguous rows before reporting an aggregate.
        position_counts: dict[int, int] = {}
        portfolio_counts: dict[int, int] = {}
        for rows, counts, label in ((positions, position_counts, 'position'),
                                    (portfolio, portfolio_counts, 'portfolio')):
            for row in rows:
                if not isinstance(row.account, str) or not row.account.strip():
                    warnings.append(f"A broker {label} lacks an account identity.")
                    continue
                if row.account != account:
                    continue
                quantity = risk_number(row.position)
                if quantity is None:
                    warnings.append(f"A broker {label} has an invalid quantity.")
                    continue
                if quantity == 0:
                    continue
                contract_id = getattr(row.contract, 'conId', 0)
                if type(contract_id) is not int or not 0 < contract_id < 2147483647:
                    warnings.append(f"A broker {label} lacks a valid contract ID.")
                    continue
                counts[contract_id] = counts.get(contract_id, 0) + 1
        if any(count != 1 for count in position_counts.values()) or any(count != 1 for count in portfolio_counts.values()):
            warnings.append("Duplicate broker position or portfolio contract IDs make valuation ambiguous.")
        if set(position_counts) != set(portfolio_counts):
            warnings.append("Broker position and portfolio contract IDs do not match.")

        for position in positions:
            if position.account != account:
                continue
            quantity = risk_number(position.position)
            average_cost = risk_number(position.avgCost)
            if quantity is None or quantity == 0:
                continue
            if isinstance(position.avgCost, bool):
                warnings.append("Average cost is invalid.")
            contract_id = getattr(position.contract, 'conId', 0)
            if type(contract_id) is not int or not 0 < contract_id < 2147483647:
                contract_id = 0
            sec_type = str(getattr(position.contract, 'secType', '') or '').upper()
            underlying_sec_type = cfd_underlying_types.get(contract_id) if sec_type == 'CFD' else None
            matches = [item for item in portfolio if item.account == account
                       and type(getattr(item.contract, 'conId', None)) is int
                       and 0 < item.contract.conId < 2147483647 and item.contract.conId == contract_id
                       and risk_number(item.position) is not None and risk_number(item.position) == quantity
                       and str(getattr(item.contract, 'secType', '') or '').upper() == sec_type
                       and getattr(item.contract, 'currency', None) == position.contract.currency]
            # BAG IDs are shared across different leg definitions. Duplicate rows
            # make even a single apparent match ambiguous.
            broker_item = (matches[0] if len(matches) == 1 and position_counts.get(contract_id) == 1
                           and portfolio_counts.get(contract_id) == 1 and sec_type != 'BAG' else None)
            estimated_mark_price = risk_number(broker_item.marketPrice) if broker_item else None
            market_value = risk_number(broker_item.marketValue) if broker_item else None
            if broker_item and isinstance(broker_item.marketPrice, bool):
                warnings.append("Broker market price is invalid.")
            option_downside_scenario = None
            option_downside_estimate = None
            futures_pnl_per_price_point = None
            futures_multiplier = None
            cfd_pnl_per_price_point = None
            if sec_type in {'OPT', 'FOP', 'EC', 'EVENT', 'WAR', 'IOPT'} and broker_item is not None:
                option_right = str(getattr(position.contract, 'right', '') or '').strip().upper()
                option_strike = contract_number(getattr(position.contract, 'strike', None))
                option_multiplier = contract_number(getattr(position.contract, 'multiplier', None))
                metadata_state = option_contract_metadata.get(contract_id) if sec_type in {'OPT', 'FOP', 'EC', 'EVENT'} else None
                if sec_type in {'OPT', 'FOP', 'EC', 'EVENT'} and metadata_state == 'event':
                    event_context = option_event_contexts.get(contract_id)
                    payout = contract_number(event_context.payout_at_expiry_if_in_the_money) if event_context else None
                    expected_mark_value = (
                        abs(quantity) * estimated_mark_price * option_multiplier
                        if estimated_mark_price is not None and option_multiplier is not None
                        and option_multiplier > 0 else None
                    )
                    event_mark_is_bounded = (
                        quantity > 0 and quantity.is_integer()
                        and event_context is not None
                        and event_context.issuer in {'FORECASTX', 'CME'}
                        and event_context.payout_currency == 'USD'
                        and getattr(position.contract, 'currency', None) == 'USD'
                        and payout is not None and payout > 0
                        and estimated_mark_price is not None and 0 <= estimated_mark_price <= payout
                        and expected_mark_value is not None and math.isfinite(expected_mark_value)
                        and market_value is not None
                        and math.isclose(market_value, expected_mark_value, rel_tol=1e-6, abs_tol=1e-6)
                        and 0 <= market_value <= payout * quantity
                    )
                    if event_mark_is_bounded:
                        # A binary long event contract can lose its current marked
                        # premium value, but its payoff/settlement and total portfolio
                        # risk remain unmodeled. This is never execution authorization.
                        option_downside_scenario = 'current_long_event_mark_value'
                        option_downside_estimate = market_value
                    else:
                        option_downside_scenario = 'event_contract_payoff_unmodeled'
                elif (sec_type == 'OPT' and quantity < 0 and option_right == 'P'
                      and metadata_state is None):
                    option_downside_scenario = 'short_put_payoff_unverified'
                elif sec_type in {'OPT', 'FOP', 'EC', 'EVENT'} and metadata_state is None:
                    option_downside_scenario = 'option_contract_classification_unverified'
                elif sec_type == 'IOPT' and quantity < 0:
                    option_downside_scenario = 'short_iopt_downside_unmodeled'
                elif sec_type == 'IOPT' and quantity > 0 and market_value is not None and market_value >= 0:
                    # Dutch warrants and structured products have product-specific
                    # payoff and multiplier conventions. Report only the broker's
                    # matched total market value for a long position; do not infer
                    # a payoff or add it to generic gross exposure.
                    option_downside_scenario = 'current_long_iopt_market_value'
                    option_downside_estimate = market_value
                elif sec_type == 'IOPT':
                    warnings.append(f"IOPT market-value scenario is unavailable for {position.contract.symbol}: matching broker value is invalid or missing.")
                elif sec_type == 'WAR' and quantity < 0:
                    option_downside_scenario = 'short_warrant_downside_unmodeled'
                elif option_multiplier is None or option_multiplier <= 0:
                    warnings.append(f"Option downside scenario is unavailable for {position.contract.symbol}: multiplier is invalid.")
                elif sec_type == 'WAR' and quantity > 0 and estimated_mark_price is not None and estimated_mark_price >= 0:
                    option_downside_scenario = 'current_long_warrant_mark_value'
                    option_downside_estimate = abs(quantity) * estimated_mark_price * option_multiplier
                elif sec_type in {'FOP', 'EC', 'EVENT'} and option_right not in {'C', 'P'}:
                    warnings.append(f"Futures option downside scenario is unavailable for {position.contract.symbol}: option right is invalid.")
                elif quantity > 0 and estimated_mark_price is not None and estimated_mark_price >= 0:
                    option_downside_scenario = 'current_long_option_mark_value'
                    option_downside_estimate = abs(quantity) * estimated_mark_price * option_multiplier
                elif sec_type in {'FOP', 'EC', 'EVENT'} and quantity < 0 and option_right in {'C', 'P'}:
                    # Futures can move in either direction without a finite
                    # contract-level bound; a short futures option therefore
                    # has no finite downside estimate, regardless of right.
                    option_downside_scenario = 'short_futures_option_unbounded'
                elif sec_type == 'OPT' and quantity < 0 and option_right == 'C':
                    option_downside_scenario = 'short_call_unbounded'
                elif (sec_type == 'OPT' and quantity < 0 and option_right == 'P'
                      and option_strike is not None and option_strike > 0):
                    option_downside_scenario = 'short_put_strike_notional'
                    option_downside_estimate = abs(quantity) * option_strike * option_multiplier
                else:
                    warnings.append(f"Option downside scenario is unavailable for {position.contract.symbol}: contract metadata or mark is invalid.")
                if option_downside_estimate is not None and not math.isfinite(option_downside_estimate):
                    option_downside_scenario = None
                    option_downside_estimate = None
                    warnings.append(f"Option downside scenario exceeds the supported numeric range for {position.contract.symbol}.")
            if sec_type == 'FUT' and broker_item is not None:
                futures_multiplier = contract_number(getattr(position.contract, 'multiplier', None))
                if futures_multiplier is None or futures_multiplier <= 0:
                    warnings.append(f"Futures price sensitivity is unavailable for {position.contract.symbol}: multiplier is invalid.")
                else:
                    futures_pnl_per_price_point = quantity * futures_multiplier
                    if not math.isfinite(futures_pnl_per_price_point):
                        futures_pnl_per_price_point = None
                        warnings.append(f"Futures price sensitivity exceeds the supported numeric range for {position.contract.symbol}.")
            if sec_type == 'CFD' and broker_item is not None:
                # IBKR documents a 1x CFD point value: one contract changes
                # by one unit of contract currency for a one-point price move.
                cfd_pnl_per_price_point = quantity
                if not math.isfinite(cfd_pnl_per_price_point):
                    cfd_pnl_per_price_point = None
                    warnings.append(f"CFD price sensitivity exceeds the supported numeric range for {position.contract.symbol}.")
            # Broker market value is not a product-independent gross exposure:
            # e.g. option premium and futures market value do not bound risk.
            cfd_gross_supported = sec_type == 'CFD' and underlying_sec_type in {'STK', 'IND', 'FUT', 'CMDTY'}
            futures_gross_supported = (
                sec_type == 'FUT' and broker_item is not None
                and estimated_mark_price is not None
                and futures_multiplier is not None and futures_multiplier > 0
            )
            basic_type = (sec_type in {'STK', 'IND', 'CRYPTO', 'FUND', 'BOND', 'CMDTY'}
                          or cfd_gross_supported or futures_gross_supported)
            estimated_notional = None
            estimated_notional_basis = None
            if sec_type in {'STK', 'IND', 'CRYPTO', 'FUND', 'BOND', 'CMDTY'}:
                # IBKR's updatePortfolio marketValue is the total value of the
                # uniquely matched position. IND, CRYPTO, FUND, BOND, and spot
                # CMDTY contracts expose their traded/base currency; use marketValue
                # directly instead of inferring face value, price scaling, or
                # a multiplier.
                estimated_notional = abs(market_value) if market_value is not None and market_value != 0 else None
                if estimated_notional is not None:
                    estimated_notional_basis = 'broker_market_value'
            elif sec_type == 'FUT':
                if not futures_gross_supported:
                    warnings.append(
                        f"Futures gross notional is unavailable for {position.contract.symbol}: "
                        "a uniquely matched broker mark and positive contract multiplier are required."
                    )
                else:
                    # A futures mark times its contract multiplier estimates
                    # gross notional. This is only a scale proxy. It is not
                    # futures margin, maximum loss, or a freshness guarantee.
                    futures_notional = abs(quantity * estimated_mark_price * futures_multiplier)
                    if math.isfinite(futures_notional):
                        estimated_notional = futures_notional
                        estimated_notional_basis = 'futures_mark_times_multiplier'
                    else:
                        warnings.append(
                            f"Futures gross notional exceeds the supported numeric range for {position.contract.symbol}."
                        )
            elif cfd_gross_supported and estimated_mark_price is not None and estimated_mark_price != 0:
                # IBKR documents a 1x CFD point value. For broker-confirmed
                # non-FX underlyings, quantity times price is the marked
                # contract unit in the contract currency.
                estimated_notional = abs(quantity * estimated_mark_price)
                if math.isfinite(estimated_notional):
                    estimated_notional_basis = 'cfd_mark_times_quantity'
                else:
                    estimated_notional = None
                    warnings.append(f"CFD gross notional exceeds the supported numeric range for {position.contract.symbol}.")
            if estimated_notional is not None and not math.isfinite(estimated_notional):
                estimated_notional = None
                estimated_notional_basis = None
                warnings.append(f"Estimated gross notional exceeds the supported numeric range for {position.contract.symbol}.")
            if not basic_type:
                if sec_type == 'CFD' and underlying_sec_type == 'CASH':
                    warnings.append("Gross exposure for FX CFD positions is not established because their cash-flow currency is not the contract currency.")
                else:
                    warnings.append(f"Gross exposure for broker security type {sec_type or '<missing>'} is not established.")
            currency = position.contract.currency
            fx_observation = fx_observations.get(currency) if isinstance(currency, str) else None
            rate = (1.0 if currency == base_currency else
                    fx_observation.estimated_conversion_rate if fx_observation is not None else None)
            base_notional = estimated_notional * rate if estimated_notional is not None and rate is not None and rate > 0 else None
            if base_notional is not None and not math.isfinite(base_notional):
                base_notional = None
            if base_notional is None and (basic_type or broker_item is None):
                warnings.append(f"No matching broker valuation or live FX quote for {position.contract.symbol} ({currency}).")
            total_gross_notional += base_notional or 0.0
            if not math.isfinite(total_gross_notional):
                warnings.append("Aggregate broker valuation exceeds the supported numeric range.")
            concentration_percent = (
                (base_notional / net_liquidation) * 100
                if base_notional is not None and net_liquidation is not None and net_liquidation > 0
                else None
            )
            if concentration_percent is not None and not math.isfinite(concentration_percent):
                concentration_percent = None
                warnings.append("Position concentration could not be represented as a finite value.")
            if base_notional is not None and (largest_position_notional is None or base_notional > largest_position_notional):
                largest_position_notional = base_notional
                largest_position_symbol = position.contract.symbol
            items.append(
                PortfolioRiskItem(
                    instrument_type=(InstrumentType.STOCK if sec_type == 'STK' else
                                     InstrumentType.FOREX if sec_type in {'CASH', 'FOREX'} else None),
                    sec_type=sec_type,
                    underlying_sec_type=underlying_sec_type,
                    con_id=contract_id,
                    multiplier=str(getattr(position.contract, 'multiplier', '') or ''),
                    symbol=position.contract.symbol,
                    currency=position.contract.currency,
                    position=quantity,
                    average_cost=average_cost,
                    estimated_mark_price=estimated_mark_price,
                    broker_market_value=market_value,
                    estimated_notional=estimated_notional,
                    estimated_notional_basis=estimated_notional_basis,
                    option_downside_scenario=option_downside_scenario,
                    option_downside_estimate=option_downside_estimate,
                    futures_pnl_per_price_point=futures_pnl_per_price_point,
                    cfd_pnl_per_price_point=cfd_pnl_per_price_point,
                    notional_base_currency=base_notional,
                    concentration_percent=concentration_percent,
                    fx_conversion_source=("same_currency" if currency == base_currency else
                                          "live_paper_quote" if fx_observation is not None else None),
                    fx_conversion_rate=rate,
                    fx_conversion_contract_id=fx_observation.con_id if fx_observation else None,
                    fx_conversion_bid_received_at=fx_observation.bid_received_at if fx_observation else None,
                    fx_conversion_ask_received_at=fx_observation.ask_received_at if fx_observation else None,
                    fx_conversion_inverse=fx_observation.inverse if fx_observation else None,
                )
            )

        largest_position_concentration_percent = (
            (largest_position_notional / net_liquidation) * 100
            if largest_position_notional is not None and net_liquidation is not None and net_liquidation > 0
            else None
        )
        if largest_position_concentration_percent is not None and not math.isfinite(largest_position_concentration_percent):
            largest_position_concentration_percent = None
            warnings.append("Largest position concentration could not be represented as a finite value.")
        return PortfolioRiskSnapshotResponse(
            account=account,
            summary_source="request_scoped" if summary_observed_at is not None else "unavailable",
            summary_observed_at=summary_observed_at,
            broker_value_freshness_verified=False,
            base_currency=base_currency,
            valuation_complete=not warnings,
            warnings=warnings,
            net_liquidation=net_liquidation,
            total_gross_notional=total_gross_notional if not warnings else None,
            largest_position_symbol=largest_position_symbol if not warnings else None,
            largest_position_notional=largest_position_notional if not warnings else None,
            largest_position_concentration_percent=largest_position_concentration_percent if not warnings else None,
            items=items,
        )

    async def get_symbol_exposure(
        self,
        *,
        instrument_type: str = "stock",
        symbol: str,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
    ) -> SymbolExposureResponse:
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if len(accounts) != 1 or not isinstance(accounts[0], str) or not accounts[0].strip():
                raise TradingValidationError("Exposure requires exactly one managed account; account selection is not implemented")
            account = accounts[0]
            broker = self._client.ib
            contract = await self._client.qualify_contract(InstrumentContractSpec(
                instrument_type=instrument_type, symbol=symbol, exchange=exchange,
                currency=currency, primary_exchange=primary_exchange,
            ))
            if isinstance(contract.conId, bool) or not isinstance(contract.conId, int) or not 0 < contract.conId < 2147483647:
                raise TradingValidationError("Exposure requires a qualified contract ID")
            positions = await self._client.positions()
            trades = await self._client.risk_open_trades()
            if any(not isinstance(getattr(t.order, "account", None), str) or not t.order.account.strip() for t in trades):
                raise TradingValidationError("Cannot assess exposure: an open order has no account identity")
            other_trades = [trade for trade in trades
                            if (getattr(trade.order, "account", "") or "") in ("", account)
                            and getattr(trade.contract, "conId", 0) != contract.conId]
            other_summary = []
            if other_trades:
                other_summary, summary_observed_at = await self._client.observe_account_summary(account=account)
                if (not isinstance(summary_observed_at, datetime) or summary_observed_at.tzinfo is None
                        or summary_observed_at.utcoffset() is None):
                    raise TradingValidationError("Account summary observation time is invalid")
            other_portfolio = await self._client.portfolio() if other_trades else []
            accounts_after = await self._client.managed_accounts()
            if (not self._client.is_connected() or self._client._session_generation != generation or self._client.ib is not broker
                    or accounts_after != accounts):
                raise TradingValidationError("Broker session changed during exposure evaluation")

        current_position = 0.0
        costs: list[float | None] = []
        unmodeled_position_count = 0
        seen_nonzero_position_ids: set[int] = set()
        for position in positions:
            if not isinstance(position.account, str) or not position.account.strip():
                raise TradingValidationError("Cannot assess exposure: a position has no account identity")
            if position.account != account:
                continue
            position_quantity = None if isinstance(position.position, bool) else self._normalize_optional_float(position.position)
            if position_quantity is None:
                raise TradingValidationError("Cannot assess exposure: position quantity is invalid")
            sec_type = str(getattr(position.contract, "secType", "") or "").upper()
            multiplier = str(getattr(position.contract, "multiplier", "") or "")
            # IBKR's GrossPositionValue covers stocks and equity options, not
            # all FX positions or balances. Until account-wide FX valuation is
            # independently verified, do not treat CASH positions as covered.
            if position_quantity and (sec_type != "STK" or multiplier not in {"", "1"}):
                unmodeled_position_count += 1
            if (isinstance(position.contract.conId, bool) or not isinstance(position.contract.conId, int)
                    or not 0 < position.contract.conId < 2147483647):
                raise TradingValidationError("Cannot assess exposure: a position has no contract ID")
            if position_quantity:
                if position.contract.conId in seen_nonzero_position_ids:
                    raise TradingValidationError("Cannot assess exposure: duplicate position contract IDs are ambiguous")
                seen_nonzero_position_ids.add(position.contract.conId)
            if position.contract.conId == contract.conId:
                current_position += position_quantity
                if not math.isfinite(current_position):
                    raise TradingValidationError("Cannot assess exposure: aggregate position is invalid")
                raw_cost = getattr(position, "avgCost", None)
                costs.append(None if isinstance(raw_cost, bool) else self._normalize_optional_float(raw_cost))

        open_buy_quantity = 0.0
        open_sell_quantity = 0.0
        open_order_count = 0
        highest_known_open_order_price = None
        open_orders_without_known_price = 0
        other_base_currency = self._account_base_currency(other_summary, account) if other_trades else None
        other_fx_rates: dict[str, float] = {}
        other_fx_observations: dict[str, FxQuoteObservation] = {}
        foreign_currencies = sorted({
            str(getattr(trade.contract, "currency", "") or "").upper()
            for trade in other_trades
            if str(getattr(trade.contract, "secType", "") or "").upper() in {"STK", "CASH"}
            and str(getattr(trade.contract, "currency", "") or "").upper() != other_base_currency
        })
        # Bound broker quote work during a broad account scan. Any currencies
        # beyond the limit remain explicitly unvalued and continue to block risk.
        for foreign_currency in foreign_currencies[:8]:
            if len(foreign_currency) != 3 or not foreign_currency.isascii() or not foreign_currency.isalpha() or not other_base_currency:
                continue
            try:
                observation = await observe_fx_quote(
                    self._client, account=account, from_currency=foreign_currency,
                    to_currency=other_base_currency,
                )
            except TradingValidationError:
                # FX feed/qualification failures leave the related pending
                # orders unvalued; a changed session remains a hard failure.
                if (not self._client.is_connected() or self._client._session_generation != generation
                        or self._client.ib is not broker
                        or list(await self._client.managed_accounts()) != accounts):
                    raise TradingValidationError("Broker session changed during exposure FX observation") from None
                continue
            if observation.session_generation != generation:
                raise TradingValidationError("Broker session changed during exposure FX observation")
            other_fx_rates[foreign_currency] = observation.estimated_conversion_rate
            other_fx_observations[foreign_currency] = observation
        if other_trades:
            if (not self._client.is_connected() or self._client._session_generation != generation
                    or self._client.ib is not broker
                    or list(await self._client.managed_accounts()) != accounts):
                raise TradingValidationError("Broker session changed during exposure FX observation")
        quote_now = datetime.now(UTC)
        for fx_currency, observation in list(other_fx_observations.items()):
            if observation.session_generation != generation:
                raise TradingValidationError("Broker session changed during exposure FX observation")
            stamps = (observation.bid_received_at, observation.ask_received_at)
            if any(stamp.tzinfo is None or stamp.utcoffset() is None
                   or (quote_now - stamp.astimezone(UTC)).total_seconds() < 0
                   or (quote_now - stamp.astimezone(UTC)).total_seconds() > self._settings.risk_quote_max_age_seconds
                   for stamp in stamps):
                other_fx_observations.pop(fx_currency)
                other_fx_rates.pop(fx_currency, None)
        other_estimate, other_unvalued = self._estimate_other_pending_orders(
            other_trades, other_portfolio, other_summary, account, other_base_currency, other_fx_rates)
        for trade in trades:
            order_account = getattr(trade.order, "account", "")
            if order_account and order_account != account:
                continue
            if (isinstance(trade.contract.conId, bool) or not isinstance(trade.contract.conId, int)
                    or not 0 < trade.contract.conId < 2147483647):
                raise TradingValidationError("Cannot assess exposure: an open order has no contract ID")
            if trade.contract.conId != contract.conId:
                continue
            open_order_count += 1
            known_prices = self._pending_order_prices(trade.order)
            if known_prices:
                high = max(known_prices)
                highest_known_open_order_price = max(highest_known_open_order_price or high, high)
            else:
                open_orders_without_known_price += 1
            raw_total = getattr(trade.order, "totalQuantity", None)
            total = None if isinstance(raw_total, bool) else self._normalize_optional_float(raw_total)
            if total is None or total <= 0:
                raise TradingValidationError("Cannot assess exposure: open order quantity is invalid")
            raw_remaining = getattr(trade.orderStatus, "remaining", None)
            remaining = None if isinstance(raw_remaining, bool) else self._normalize_optional_float(raw_remaining)
            if remaining is not None and (remaining < 0 or remaining > total):
                raise TradingValidationError("Cannot assess exposure: remaining order quantity is invalid")
            # ib_async initializes PendingSubmit.remaining to zero before IB
            # acknowledges the order. A still-open zero is not proof of no risk.
            quantity = remaining if remaining is not None and remaining > 0 else total
            if trade.order.action == "BUY":
                open_buy_quantity += quantity
            elif trade.order.action == "SELL":
                open_sell_quantity += quantity
            else:
                raise TradingValidationError("Cannot assess exposure: open order side is unknown")
            if not math.isfinite(open_buy_quantity) or not math.isfinite(open_sell_quantity):
                raise TradingValidationError("Cannot assess exposure: aggregate open order quantity is invalid")

        net_open_order_quantity = open_buy_quantity - open_sell_quantity
        directional_exposure = "flat"
        combined_position = current_position + net_open_order_quantity
        if combined_position > 0:
            directional_exposure = "long"
        elif combined_position < 0:
            directional_exposure = "short"

        return SymbolExposureResponse(
            instrument_type=instrument_type,
            symbol=symbol,
            con_id=contract.conId,
            exchange=exchange,
            currency=currency,
            primary_exchange=primary_exchange,
            current_position=current_position,
            average_cost=costs[0] if len(costs) == 1 else None,
            open_buy_quantity=open_buy_quantity,
            open_sell_quantity=open_sell_quantity,
            open_order_count=open_order_count,
            highest_known_open_order_price=highest_known_open_order_price,
            open_orders_without_known_price=open_orders_without_known_price,
            unmodeled_position_count=unmodeled_position_count,
            other_open_order_count=len(other_trades),
            other_open_orders_unvalued=other_unvalued,
            other_open_order_base_currency=other_base_currency,
            other_open_order_estimated_base_notional=other_estimate,
            other_open_order_fx_quotes=[PendingOrderFxQuoteEvidence(
                currency=item.from_currency,
                conversion_rate=item.estimated_conversion_rate,
                contract_id=item.con_id,
                bid_received_at=item.bid_received_at,
                ask_received_at=item.ask_received_at,
                session_generation=item.session_generation,
                inverse=item.inverse,
            ) for item in other_fx_observations.values()],
            net_open_order_quantity=net_open_order_quantity,
            has_position=not math.isclose(current_position, 0.0),
            has_open_orders=open_order_count > 0,
            directional_exposure=directional_exposure,
        )

    async def get_order_conflicts(
        self,
        *,
        instrument_type: str = "stock",
        symbol: str,
        action: str,
        quantity: float,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
    ) -> SymbolConflictResponse:
        exposure = await self.get_symbol_exposure(
            instrument_type=instrument_type,
            symbol=symbol,
            exchange=exchange,
            currency=currency,
            primary_exchange=primary_exchange,
        )
        reasons: list[str] = []
        if exposure.has_open_orders:
            reasons.append("Existing open orders already exist for this symbol")
        if action == "BUY" and exposure.open_buy_quantity > 0:
            reasons.append("Duplicate buy-side open order exists")
        if action == "SELL" and exposure.open_sell_quantity > 0:
            reasons.append("Duplicate sell-side open order exists")
        if action == "SELL" and exposure.current_position <= 0 and quantity > 0:
            reasons.append("Sell order may open a short position")
        severity = "warning" if reasons else "ok"
        if exposure.has_open_orders and len(reasons) >= 2:
            severity = "error"
        return SymbolConflictResponse(
            instrument_type=instrument_type,
            symbol=symbol,
            con_id=exposure.con_id,
            conflict_detected=bool(reasons),
            severity=severity,
            reasons=reasons,
            current_position=exposure.current_position,
            open_buy_quantity=exposure.open_buy_quantity,
            open_sell_quantity=exposure.open_sell_quantity,
        )

    async def get_cash_sizing(self, request: CashSizingRequest) -> CashSizingResponse:
        warnings: list[str] = []
        account = None
        fx_observation: FxQuoteObservation | None = None
        fx_conversion_rate: float | None = None
        fx_conversion_source: Literal['same_currency', 'live_paper_quote'] | None = None
        quote_currency = request.currency.strip().upper()
        if request.instrument_type == 'forex':
            symbol = request.symbol.strip().upper()
            if not symbol.isascii() or not symbol.isalpha() or len(symbol) not in {3, 6}:
                raise TradingValidationError("Forex sizing requires a three-letter base or six-letter currency pair")
            if len(symbol) == 6:
                quote_currency = symbol[3:]
        if len(quote_currency) != 3 or not quote_currency.isascii() or not quote_currency.isalpha():
            raise TradingValidationError("Sizing requires a three-letter quote currency")
        if request.budget_type != "cash":
            async with self._request_lock:
                generation, accounts = await self._capture_risk_accounts()
                if len(accounts) != 1 or not isinstance(accounts[0], str) or not accounts[0].strip():
                    raise TradingValidationError("Percentage sizing requires exactly one managed account")
                account = accounts[0]
                summary, _observed_at = await self._client.observe_account_summary(account=account)
                base_currency = self._account_base_currency(summary, account)
                await self._verify_risk_session(generation, accounts, "Broker session changed during sizing")
            if self._preferred_account(summary) != account:
                raise TradingValidationError("Account summary does not identify the managed account")
            base_currency = self._account_base_currency(summary, account)
            buying_power = self._base_currency_amount(summary, "BuyingPower", account, base_currency)
            net_liquidation = self._base_currency_amount(summary, "NetLiquidation", account, base_currency)
            required_amount = (buying_power if request.budget_type == 'buying_power_percent'
                               else net_liquidation)
            if required_amount is None:
                label = 'Buying power' if request.budget_type == 'buying_power_percent' else 'Net liquidation'
                raise TradingValidationError(f"{label} is unavailable")
            if not account or not base_currency:
                raise TradingValidationError("Account currency is unavailable for sizing")
            if quote_currency == base_currency:
                fx_conversion_rate = 1.0
                fx_conversion_source = 'same_currency'
            else:
                # Account-summary ExchangeRate rows are cached, may be stale,
                # and do not carry a request-correlated quote receipt time.
                # Use only a live, uniquely qualified Paper quote. No cached or
                # delayed fallback is permitted for cross-currency sizing.
                fx_observation = await observe_fx_quote(
                    self._client,
                    account=account,
                    from_currency=quote_currency,
                    to_currency=base_currency,
                )
                if fx_observation.session_generation != generation:
                    raise TradingValidationError("Broker session changed during sizing")
                fx_conversion_rate = fx_observation.estimated_conversion_rate
                fx_conversion_source = 'live_paper_quote'
                await self._verify_risk_session(generation, accounts, "Broker session changed during sizing")
            if (not isinstance(fx_conversion_rate, (int, float)) or isinstance(fx_conversion_rate, bool)
                    or not math.isfinite(fx_conversion_rate) or fx_conversion_rate <= 0):
                raise TradingValidationError("FX conversion quote is unavailable for sizing")
            buying_power = buying_power / fx_conversion_rate if buying_power is not None else None
            net_liquidation = net_liquidation / fx_conversion_rate if net_liquidation is not None else None

        if request.budget_type != "cash":
            warnings.append("Sizing is an estimate; account values are not freshness-verified and it does not authorize orders")
            if fx_observation is not None:
                warnings.append("FX conversion uses a live Paper quote and may change before execution; account-wide cash valuation is unverified")

        if request.budget_type == "cash":
            notional_budget = request.budget_value
        elif request.budget_type == "buying_power_percent":
            if buying_power is None:
                raise TradingValidationError("Buying power is unavailable")
            notional_budget = buying_power * (request.budget_value / 100)
            if request.budget_value > 100:
                warnings.append("Requested buying_power_percent exceeds 100%")
        else:
            if net_liquidation is None:
                raise TradingValidationError("Net liquidation is unavailable")
            notional_budget = net_liquidation * (request.budget_value / 100)
            if request.budget_value > 100:
                warnings.append("Requested net_liquidation_percent exceeds 100%")

        if not math.isfinite(notional_budget) or notional_budget < 0:
            raise TradingValidationError("Sizing budget is invalid or exceeds the supported numeric range")
        whole_units = Fraction(str(notional_budget)) / Fraction(str(request.reference_price))
        max_whole_shares = whole_units.numerator // whole_units.denominator
        if max_whole_shares > 2**53 - 1 or abs(request.current_position) > 2**53 - 1:
            raise TradingValidationError("Sizing quantity exceeds the supported exact integer range")
        projected_position = request.current_position + max_whole_shares
        if not math.isfinite(projected_position) or abs(projected_position) > 2**53 - 1:
            raise TradingValidationError("Sizing quantity exceeds the supported exact integer range")
        if max_whole_shares == 0:
            warnings.append("Budget is too small to buy a single whole share at the reference price")

        return CashSizingResponse(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            reference_price=request.reference_price,
            budget_type=request.budget_type,
            budget_value=request.budget_value,
            notional_budget=notional_budget,
            budget_currency=quote_currency,
            account=account,
            fx_conversion_source=fx_conversion_source,
            fx_conversion_rate=fx_conversion_rate,
            fx_conversion_contract_id=fx_observation.con_id if fx_observation else None,
            fx_conversion_bid_received_at=fx_observation.bid_received_at if fx_observation else None,
            fx_conversion_ask_received_at=fx_observation.ask_received_at if fx_observation else None,
            fx_conversion_inverse=fx_observation.inverse if fx_observation else None,
            quantity_unit='base_currency_units' if request.instrument_type == 'forex' else 'shares',
            max_whole_shares=max_whole_shares,
            current_position=request.current_position,
            projected_position=projected_position,
            warnings=warnings,
        )

    async def get_execution_guardrails(self, request: OrderPreviewRequest, *, expected_account: str | None = None) -> ExecutionGuardrailsResponse:
        warnings: list[str] = []
        blockers: list[str] = []
        checks: list[str] = []

        snapshot = await self.get_instrument_snapshot(
            InstrumentContractSpec(
                instrument_type=request.instrument_type,
                symbol=request.symbol,
                exchange=request.exchange,
                currency=request.currency,
                primary_exchange=request.primary_exchange,
            )
        )
        exposure = await self.get_symbol_exposure(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            exchange=request.exchange,
            currency=request.currency,
            primary_exchange=request.primary_exchange,
        )
        conflicts = await self.get_order_conflicts(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            action=request.action,
            quantity=request.quantity,
            exchange=request.exchange,
            currency=request.currency,
            primary_exchange=request.primary_exchange,
        )
        account_risk = await self.get_account_risk_snapshot()
        profile = self._policy_profile()
        warnings.append(exposure.order_visibility_notice)
        warnings.append("Underlying broker account-value freshness and completeness are not verified")
        warnings.append("Gross exposure estimate includes visible pending orders at known prices; it is not a daily exposure calculation or a bound on execution price")

        if expected_account is not None and account_risk.account != expected_account:
            blockers.append("Risk account does not match the broker account selected for submission")
        if expected_account is not None and not exposure.con_id:
            blockers.append("Risk evaluation did not resolve a broker contract ID")
        if expected_account is not None and snapshot.quote_available and snapshot.con_id != exposure.con_id:
            blockers.append("Market quote contract does not match the risk-checked contract")
        if expected_account is not None and conflicts.con_id != exposure.con_id:
            blockers.append("Order conflict check contract does not match the risk-checked contract")

        # The current daily limit uses gross holdings, not today's accumulated
        # exposure. Never claim that it protects a live account.
        if profile.name == "live":
            blockers.append(
                "Live execution is blocked until verified cumulative daily exposure is enforced"
            )

        if request.quantity > self._settings.max_order_quantity:
            blockers.append(
                f"Requested quantity {request.quantity} exceeds max_order_quantity={self._settings.max_order_quantity}"
            )
        else:
            checks.append("Quantity is within configured max_order_quantity")

        effective_limit_price = request.limit_price or request.entry_limit_price

        if request.order_type != "BRACKET" and request.take_profit_price is not None:
            blockers.append(
                "take_profit_price is only supported on BRACKET orders or the position exit OCA endpoint"
            )

        if request.order_type not in {"STP", "STP LMT", "BRACKET"} and request.stop_price is not None:
            blockers.append("stop_price is only supported on stop, stop-limit, BRACKET, or position exit OCA orders")

        if request.order_type == "LMT" and effective_limit_price is None:
            blockers.append("LMT orders require limit_price")
        elif request.order_type == "LMT":
            checks.append("Limit order includes limit_price")

        if request.order_type == "STP" and request.stop_price is None:
            blockers.append("STP orders require stop_price")
        elif request.order_type == "STP":
            checks.append("Stop order includes stop_price")

        if request.order_type == "STP LMT":
            if request.limit_price is None or request.stop_price is None:
                blockers.append("STP LMT orders require both limit_price and stop_price")
            else:
                checks.append("Stop-limit order includes both limit and stop prices")

        if request.order_type == "BRACKET":
            if request.entry_limit_price is None or request.take_profit_price is None or request.stop_price is None:
                blockers.append("BRACKET orders require entry_limit_price, take_profit_price, and stop_price")
            else:
                checks.append("Bracket order includes entry, take-profit, and stop prices")

        if snapshot.data_mode != "live":
            warnings.append(f"Quote is using {snapshot.data_mode} data rather than live market data")
        else:
            checks.append("Quote is using live market data")

        if not snapshot.quote_available:
            if self._settings.risk_allow_orders_without_quote:
                warnings.append(
                    "No usable market quote is currently available; execution is proceeding because risk_allow_orders_without_quote is enabled"
                )
            else:
                blockers.append("No usable market quote is currently available for this symbol")
            if snapshot.availability_note:
                warnings.append(snapshot.availability_note)
        else:
            checks.append("A usable market quote is available")

        if not snapshot.has_two_sided_market:
            warnings.append("Bid/ask market is incomplete; slippage risk is higher")
        else:
            checks.append("Bid/ask market is available")
        if snapshot.bid is not None and snapshot.ask is not None and snapshot.bid > snapshot.ask:
            blockers.append("Crossed bid/ask market cannot be used for execution risk")

        reference_price = self._reference_price_for_order(snapshot=snapshot, request=request)
        estimated_notional: float | None = None
        estimated_resulting_position_notional: float | None = None
        estimated_notional_base: float | None = None
        estimated_resulting_position_notional_base: float | None = None
        fx_rate: float | None = None
        quote_currency = (request.symbol[-3:].upper() if request.instrument_type == "forex" and len(request.symbol) == 6
                          else request.currency.upper())
        fx_observation: FxQuoteObservation | None = None
        cross_currency_quote_unavailable = False
        concentration_after_trade_percent: float | None = None
        approval_required = False

        if exposure.open_orders_without_known_price:
            blockers.append("Cannot assess pending exposure: visible open orders have no usable limit or stop price")

        if exposure.unmodeled_position_count:
            blockers.append("Cannot assess gross exposure: existing positions include products without a verified exposure model")

        if reference_price is None:
            blockers.append("Unable to estimate notional because no reliable reference price is available")
        else:
            estimated_notional = abs(request.quantity) * reference_price
            position_reference_price = max(reference_price, exposure.highest_known_open_order_price or 0)
            # Each side can fill independently; opposite orders must not cancel
            # each other out when bounding potential position size.
            potential_long = exposure.current_position + exposure.open_buy_quantity + (request.quantity if request.action == "BUY" else 0)
            potential_short = exposure.current_position - exposure.open_sell_quantity - (request.quantity if request.action == "SELL" else 0)
            estimated_resulting_position_notional = max(abs(potential_long), abs(potential_short)) * position_reference_price
            if not all(math.isfinite(value) for value in (estimated_notional, potential_long, potential_short,
                                                           estimated_resulting_position_notional)):
                raise TradingValidationError("Risk estimate exceeds the supported numeric range")
            if account_risk.account and account_risk.base_currency not in (None, "", "BASE") and quote_currency == account_risk.base_currency:
                fx_rate = 1.0
            elif account_risk.account and account_risk.base_currency not in (None, "", "BASE"):
                # A live quote improves the advisory estimate, but it does not
                # authorize a cross-currency order. Submission still needs
                # quote revalidation at the broker-effect boundary and verified
                # account-wide exposure.
                quote_generation = getattr(self._client, "_session_generation", None)
                if type(quote_generation) is not int or quote_generation <= 0:
                    cross_currency_quote_unavailable = True
                    blockers.append("Cross-currency risk requires an available live Paper FX quote")
                else:
                    try:
                        fx_observation = await observe_fx_quote(
                            self._client, account=account_risk.account,
                            from_currency=quote_currency, to_currency=account_risk.base_currency,
                        )
                        if fx_observation.session_generation != quote_generation:
                            raise TradingValidationError("Broker session changed during FX risk observation")
                        await self._verify_risk_session(
                            quote_generation, [account_risk.account], "Broker session changed during FX risk observation",
                        )
                        fx_rate = fx_observation.estimated_conversion_rate
                    except TradingValidationError:
                        # A changed account/session remains a hard failure;
                        # ordinary quote unavailability leaves the estimate empty.
                        await self._verify_risk_session(
                            quote_generation, [account_risk.account], "Broker session changed during FX risk observation",
                        )
                        cross_currency_quote_unavailable = True
                        blockers.append("Cross-currency risk requires an available live Paper FX quote")
                if fx_observation is not None:
                    blockers.append("Cross-currency submission requires FX revalidation at send time and verified account-wide exposure")
            if fx_rate is not None and fx_rate > 0:
                converted_trade = estimated_notional * fx_rate
                converted_position = estimated_resulting_position_notional * fx_rate
                if math.isfinite(converted_trade) and math.isfinite(converted_position):
                    estimated_notional_base = converted_trade
                    estimated_resulting_position_notional_base = converted_position
            if estimated_notional_base is None or estimated_resulting_position_notional_base is None:
                blockers.append("Cannot compare policy limits: account base-currency valuation is unavailable")
            if (cross_currency_quote_unavailable or exposure.open_orders_without_known_price or estimated_resulting_position_notional_base is None
                    or account_risk.net_liquidation is None or not math.isfinite(account_risk.net_liquidation)
                    or account_risk.net_liquidation <= 0):
                blockers.append("Cannot calculate concentration: account currency, exchange rate, or net liquidation is unavailable")
            else:
                concentration_after_trade_percent = estimated_resulting_position_notional_base / account_risk.net_liquidation * 100

            if estimated_notional_base is not None and estimated_notional_base > profile.max_trade_notional:
                blockers.append(
                    f"Estimated trade notional {estimated_notional_base:.2f} {account_risk.base_currency} exceeds {profile.name} max_trade_notional={profile.max_trade_notional:.2f}"
                )
            elif estimated_notional_base is not None:
                checks.append("Estimated trade notional is within policy limit")

            if estimated_resulting_position_notional_base is not None and estimated_resulting_position_notional_base > profile.max_position_notional:
                blockers.append(
                    "Estimated resulting position notional "
                    f"{estimated_resulting_position_notional_base:.2f} {account_risk.base_currency} exceeds {profile.name} max_position_notional={profile.max_position_notional:.2f}"
                )
            elif exposure.open_orders_without_known_price:
                blockers.append("Cannot compare position notional: visible order prices are unavailable")
            elif estimated_resulting_position_notional_base is not None:
                checks.append("Estimated resulting position notional is within policy limit")

            if (
                concentration_after_trade_percent is not None
                and concentration_after_trade_percent > profile.max_symbol_concentration_pct
            ):
                blockers.append(
                    "Estimated symbol concentration after trade "
                    f"{concentration_after_trade_percent:.2f}% exceeds {profile.name} max_symbol_concentration_pct={profile.max_symbol_concentration_pct:.2f}%"
                )
            elif concentration_after_trade_percent is not None and math.isfinite(concentration_after_trade_percent):
                checks.append("Estimated symbol concentration is within policy limit")
            elif concentration_after_trade_percent is not None:
                blockers.append("Cannot calculate concentration: numeric range exceeded")

            gross_position_value = account_risk.gross_position_value
            pending_notional_base = ((exposure.open_buy_quantity + exposure.open_sell_quantity) * position_reference_price * fx_rate
                                     if fx_rate is not None and fx_rate > 0 else None)
            if exposure.other_open_orders_unvalued:
                blockers.append("Cannot calculate gross exposure: visible orders on other contracts could not be valued")
            elif exposure.other_open_order_count and exposure.other_open_order_base_currency != account_risk.base_currency:
                blockers.append("Cannot calculate gross exposure: other-order base currency differs from the risk account")
            elif (gross_position_value is None or not math.isfinite(gross_position_value) or gross_position_value < 0
                    or estimated_notional_base is None or pending_notional_base is None
                    or not math.isfinite(pending_notional_base)):
                blockers.append("Cannot calculate gross exposure: account value or exchange rate is unavailable")
            elif (gross_position_value + estimated_notional_base + pending_notional_base
                  + exposure.other_open_order_estimated_base_notional > profile.max_daily_new_exposure):
                blockers.append(
                    f"Estimated gross exposure exceeds {profile.name} max_daily_new_exposure={profile.max_daily_new_exposure:.2f}; cumulative daily exposure is not calculated"
                )

        open_order_count_symbol = exposure.open_order_count
        if open_order_count_symbol >= profile.max_open_orders_per_symbol:
            blockers.append(
                f"Open order count for symbol exceeds {profile.name} max_open_orders_per_symbol={profile.max_open_orders_per_symbol}"
            )
        elif conflicts.conflict_detected:
            warnings.extend(conflicts.reasons)
        else:
            checks.append("No duplicate-order conflicts detected in visible orders")

        if request.action == "BUY" and request.position_intent == "reduce":
            remaining_reducible_position = max(-exposure.current_position - exposure.open_buy_quantity, 0.0)
            if exposure.current_position >= 0:
                blockers.append("Buy reduction requires an existing short position")
            elif request.quantity > remaining_reducible_position:
                blockers.append("Buy quantity exceeds currently reducible short position after accounting for existing open buy orders")
            else:
                checks.append("Buy quantity stays within the currently held short position")

        if request.action == "SELL":
            remaining_reducible_position = max(exposure.current_position - exposure.open_sell_quantity, 0.0)
            if request.position_intent in {"auto", "reduce"}:
                if exposure.current_position <= 0:
                    blockers.append(
                        "Sell order would open or increase a short position. Use position_intent='open_short' only when that is deliberate."
                    )
                elif request.quantity > remaining_reducible_position:
                    blockers.append(
                        "Sell quantity exceeds currently reducible long position after accounting for existing open sell orders"
                    )
                else:
                    checks.append("Sell quantity stays within the currently held long position")
            elif request.position_intent == "open_short":
                warnings.append("Short-selling intent is explicit and will be treated as higher-risk execution")
                if request.order_type == "MKT":
                    blockers.append("Short entries must use price-controlled orders, not market orders")
                else:
                    checks.append("Explicit short intent uses a price-controlled order")

        if request.order_type == "MKT" and profile.block_delayed_market_orders and snapshot.data_mode != "live":
            blockers.append("Market orders are blocked when only delayed market data is available")

        market_spread_bps = None
        if request.order_type == "MKT":
            bid, ask = snapshot.bid, snapshot.ask
            now = datetime.now(UTC)
            for side, received in (("bid", snapshot.bid_received_at), ("ask", snapshot.ask_received_at)):
                if received is None or received.tzinfo is None or received.utcoffset() is None:
                    blockers.append(f"Market order requires a live {side} price receipt time")
                else:
                    age = (now - received.astimezone(UTC)).total_seconds()
                    if age < 0 or age > self._settings.risk_quote_max_age_seconds:
                        blockers.append(f"Market order {side} price receipt time is stale or in the future")
            if snapshot.data_mode != "live":
                blockers.append("Market order requires a live feed with independently timed bid and ask")
            if (bid is None or ask is None or not math.isfinite(bid) or not math.isfinite(ask)
                    or bid <= 0 or ask <= 0 or bid > ask):
                blockers.append("Market orders require a valid, uncrossed two-sided bid and ask")
            else:
                market_spread_bps = ((ask - bid) / (bid + (ask - bid) / 2)) * 10000
                if not math.isfinite(market_spread_bps):
                    market_spread_bps = None
                    blockers.append("Market order spread cannot be calculated reliably")

        if request.order_type == "MKT" and market_spread_bps is not None and market_spread_bps > profile.max_market_spread_bps:
            blockers.append(
                f"Market order blocked because spread {market_spread_bps:.1f} bps exceeds policy max_market_spread_bps={profile.max_market_spread_bps:.1f}"
            )

        if (
            request.order_type == "MKT"
            and profile.require_limit_for_wide_spread
            and market_spread_bps is not None
            and market_spread_bps > profile.wide_spread_bps
        ):
            blockers.append(
                f"Market order blocked because spread {market_spread_bps:.1f} bps exceeds policy wide_spread_bps={profile.wide_spread_bps:.1f}; use a limit order"
            )

        if request.approval_mode == "force_approval":
            approval_required = True
        elif profile.require_approval_for_all:
            approval_required = True
        elif estimated_notional_base is not None and estimated_notional_base >= profile.approval_trade_notional:
            approval_required = True
        if request.action == "SELL" and request.position_intent == "open_short":
            approval_required = True

        if not self._settings.allow_paper_orders:
            warnings.append("Order submission is currently disabled by configuration")
        else:
            checks.append("Order submission is enabled by configuration")

        if self._settings.ib_read_only:
            blockers.append("Broker connection is configured read-only; side-effecting order submission is blocked")

        try:
            account_value_execution_gate.require_verified_account_values()
        except TradingValidationError as exc:
            blockers.append(exc.message)

        from app.services.risk.account_observation_deadline import require_recent_account_observation
        if account_risk.summary_source != "request_scoped":
            blockers.append("Request-scoped account observation is required for submission")
        else:
            try:
                require_recent_account_observation(account_risk.summary_observed_at,
                                                   self._settings.risk_account_observation_max_age_seconds)
            except PreSendAccountObservationRejected as exc:
                blockers.append(exc.message)

        policy_decision = "blocked" if blockers else "allowed_with_approval" if approval_required else "allowed"
        severity = "error" if blockers else "warning" if warnings or approval_required else "ok"
        execution_quality = snapshot.quote_quality
        response = ExecutionGuardrailsResponse(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            con_id=exposure.con_id,
            action=request.action,
            quantity=request.quantity,
            order_type=request.order_type,
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            time_in_force=request.time_in_force,
            allowed=not blockers,
            policy_decision=policy_decision,
            approval_required=approval_required,
            severity=severity,
            warnings=warnings,
            blockers=blockers,
            checks=checks,
            estimated_notional=estimated_notional,
            estimated_resulting_position_notional=estimated_resulting_position_notional,
            notional_currency=quote_currency,
            account=account_risk.account,
            base_currency=account_risk.base_currency,
            exchange_rate_to_base=fx_rate,
            fx_conversion_source=("same_currency" if fx_rate == 1.0 and quote_currency == account_risk.base_currency
                                  else "live_paper_quote" if fx_observation is not None else None),
            fx_conversion_contract_id=fx_observation.con_id if fx_observation else None,
            fx_conversion_session_generation=fx_observation.session_generation if fx_observation else None,
            fx_conversion_bid_received_at=fx_observation.bid_received_at if fx_observation else None,
            fx_conversion_ask_received_at=fx_observation.ask_received_at if fx_observation else None,
            fx_conversion_inverse=fx_observation.inverse if fx_observation else None,
            other_open_order_fx_quotes=exposure.other_open_order_fx_quotes,
            account_summary_source=account_risk.summary_source,
            account_summary_observed_at=account_risk.summary_observed_at,
            estimated_notional_base=estimated_notional_base,
            estimated_resulting_position_notional_base=estimated_resulting_position_notional_base,
            concentration_after_trade_percent=concentration_after_trade_percent,
            execution_quality=execution_quality,
            bid_received_at=snapshot.bid_received_at if request.order_type == "MKT" else None,
            ask_received_at=snapshot.ask_received_at if request.order_type == "MKT" else None,
        )
        if blockers:
            self._remember_policy_block(response)
        return response

    async def advise_order(self, request: OrderPreviewRequest) -> OrderAdvisorResponse:
        snapshot = await self.get_instrument_snapshot(
            InstrumentContractSpec(
                instrument_type=request.instrument_type,
                symbol=request.symbol,
                exchange=request.exchange,
                currency=request.currency,
                primary_exchange=request.primary_exchange,
            )
        )
        guardrails = await self.get_execution_guardrails(request)

        rationale: list[str] = []
        warnings = list(guardrails.warnings)
        reference_price = self._reference_price_for_order(snapshot=snapshot, request=request)
        recommended_order_type = request.order_type
        suggested_limit_price: float | None = None

        if snapshot.data_mode != "live":
            if snapshot.data_mode == "unavailable":
                rationale.append("No usable market quote is available, so execution decisions are not credible")
            else:
                rationale.append("Only delayed market data is available, so price confidence is lower")
        else:
            rationale.append("Live market data is available for execution decisions")

        if request.order_type == "MKT":
            if snapshot.has_two_sided_market and snapshot.spread_bps is not None and snapshot.spread_bps <= self._policy_profile().wide_spread_bps:
                rationale.append(f"Spread is tight at {snapshot.spread_bps:.1f} bps, so market execution is acceptable")
            else:
                recommended_order_type = "LMT"
                suggested_limit_price = snapshot.ask if request.action == "BUY" else snapshot.bid
                rationale.append("Market order quality is weak, so a limit order is safer")

        if request.order_type == "BRACKET":
            rationale.append("Bracket orders reduce unattended downside by linking exit logic to entry")
        if request.order_type in {"STP", "STP LMT"}:
            rationale.append("Stop-based orders are best used as protective or breakout logic, not blind entry")

        if not guardrails.allowed:
            rationale.append("Guardrail blockers must be resolved before any submission")

        return OrderAdvisorResponse(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            action=request.action,
            quantity=request.quantity,
            recommended_order_type=recommended_order_type,
            suggested_limit_price=suggested_limit_price,
            reference_price=reference_price,
            data_mode=snapshot.data_mode,
            approval_required=guardrails.approval_required,
            rationale=rationale,
            warnings=warnings + guardrails.blockers,
            blockers=guardrails.blockers,
        )

    async def evaluate_trade_candidate(self, request: OrderPreviewRequest) -> TradeCandidateEvaluationResponse:
        market_snapshot = await self.get_instrument_snapshot(
            InstrumentContractSpec(
                instrument_type=request.instrument_type,
                symbol=request.symbol,
                exchange=request.exchange,
                currency=request.currency,
                primary_exchange=request.primary_exchange,
            )
        )
        symbol_exposure = await self.get_symbol_exposure(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            exchange=request.exchange,
            currency=request.currency,
            primary_exchange=request.primary_exchange,
        )
        guardrails = await self.get_execution_guardrails(request)
        advice = await self.advise_order(request)
        return TradeCandidateEvaluationResponse(
            market_snapshot=market_snapshot,
            symbol_exposure=symbol_exposure,
            guardrails=guardrails,
            advice=advice,
        )

    async def preview_open_position(self, request: OpenPositionRequest) -> PositionActionPlanResponse:
        normalized = self._normalize_open_position_request(request)
        preview = await self.preview_order(normalized)
        guardrails = await self.get_execution_guardrails(normalized)
        advice = await self.advise_order(normalized)
        return PositionActionPlanResponse(
            normalized_order=normalized,
            preview=preview,
            guardrails=guardrails,
            advice=advice,
        )

    async def submit_open_position(self, request: OpenPositionRequest) -> OrderSubmissionResponse:
        normalized = self._normalize_open_position_request(request)
        return await self.submit_order(normalized)

    async def preview_reduce_position(self, request: ReducePositionRequest) -> PositionActionPlanResponse:
        normalized, _ = await self._normalize_reduce_position_request(request)
        preview = await self.preview_order(normalized)
        guardrails = await self.get_execution_guardrails(normalized)
        advice = await self.advise_order(normalized)
        return PositionActionPlanResponse(
            normalized_order=normalized,
            preview=preview,
            guardrails=guardrails,
            advice=advice,
        )

    async def submit_reduce_position(self, request: ReducePositionRequest) -> OrderSubmissionResponse:
        async with self._runtime.execution_lock:
            with execution_guard.hold("submit_reduce_position"):
                binding = await self._capture_paper_order_binding()
                replay = submission_journal.replay("reduce", request, account=binding[1])
                if replay is not None:
                    return replay
                normalized, con_id = await self._normalize_reduce_position_request(request)
                return await self._submit_order_locked(normalized, _binding=binding, _expected_con_id=con_id,
                                                       _journal_operation="reduce", _journal_request=request)

    async def preview_position_exit_oca(self, request: PositionExitOcaRequest) -> OcaPairRiskPreviewResponse:
        """Observe each leg and a both-fill scenario; never authorize submission."""
        if request.take_profit_price <= request.stop_loss_price:
            raise TradingValidationError("Long OCA exit requires take_profit_price above stop_loss_price")
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if len(accounts) != 1 or not isinstance(accounts[0], str) or not accounts[0].strip():
                raise TradingValidationError("OCA preview requires exactly one managed account")
            mode = self._client.connected_mode
            if mode not in {"paper", "live"}:
                raise TradingValidationError("Broker mode is unavailable for OCA preview")
            await self._verify_risk_session(generation, accounts, "Broker session changed during OCA preview")
        exposure = await self.get_symbol_exposure(instrument_type=request.instrument_type, symbol=request.symbol,
            exchange=request.exchange, currency=request.currency, primary_exchange=request.primary_exchange)
        if exposure.con_id is None or exposure.con_id <= 0:
            raise TradingValidationError("OCA preview requires a positive qualified contract ID")
        position, open_sells = exposure.current_position, exposure.open_sell_quantity
        if not math.isfinite(position) or not math.isfinite(open_sells) or open_sells < 0:
            raise TradingValidationError("OCA preview position or pending sell quantity is invalid")
        if position <= 0:
            raise TradingValidationError("OCA exit preview requires an existing long position")
        common = dict(instrument_type=request.instrument_type, symbol=request.symbol, action="SELL",
            quantity=request.quantity, position_intent="reduce", exchange=request.exchange,
            currency=request.currency, primary_exchange=request.primary_exchange, time_in_force=request.time_in_force,
            requester=request.requester, request_source=request.request_source, agent_id=request.agent_id,
            run_id=request.run_id, strategy_id=request.strategy_id)
        take_profit = await self.get_execution_guardrails(
            OrderPreviewRequest(**common, order_type="LMT", limit_price=request.take_profit_price),
            expected_account=accounts[0])
        stop_loss = await self.get_execution_guardrails(
            OrderPreviewRequest(**common, order_type="STP", stop_price=request.stop_loss_price),
            expected_account=accounts[0])
        account_risk = await self.get_account_risk_snapshot()
        final_exposure = await self.get_symbol_exposure(instrument_type=request.instrument_type, symbol=request.symbol,
            exchange=request.exchange, currency=request.currency, primary_exchange=request.primary_exchange)
        async with self._request_lock:
            await self._verify_risk_session(generation, accounts, "Broker session changed during OCA preview")
        fields = ("con_id", "current_position", "open_sell_quantity", "open_buy_quantity", "open_order_count",
                  "highest_known_open_order_price", "open_orders_without_known_price", "unmodeled_position_count",
                  "other_open_order_count", "other_open_orders_unvalued", "other_open_order_base_currency",
                  "other_open_order_estimated_base_notional")
        if any(getattr(exposure, field) != getattr(final_exposure, field) for field in fields):
            raise TradingValidationError("OCA preview exposure changed during observation")
        if self._client.connected_mode != mode:
            raise TradingValidationError("Broker mode changed during OCA preview")
        if any(leg.account != accounts[0] or leg.con_id != exposure.con_id or leg.action != "SELL"
               or leg.quantity != request.quantity or leg.order_type != expected_type
               for leg, expected_type in ((take_profit, "LMT"), (stop_loss, "STP"))):
            raise TradingValidationError("OCA preview legs do not match the selected account, contract or order")
        # Decimal.from_float preserves the exact represented input for this
        # hypothetical; it does not make the broker observations complete.
        with localcontext() as context:
            context.prec = 1600
            both = (Decimal.from_float(position) - Decimal.from_float(open_sells)
                    - Decimal.from_float(request.quantity) * 2)
        try:
            projected = float(both)
            short = float(max(Decimal(0), -both))
        except (OverflowError, ValueError) as exc:
            raise TradingValidationError("OCA preview scenario exceeds supported range") from exc
        if not math.isfinite(projected) or not math.isfinite(short):
            raise TradingValidationError("OCA preview scenario exceeds supported range")
        if account_risk.account is not None and account_risk.account != accounts[0]:
            raise TradingValidationError("OCA preview account-risk observation does not match the selected account")
        if account_risk.connected_mode != mode:
            raise TradingValidationError("OCA preview account-risk mode does not match the broker session")
        from app.services.oca_pair_policy import estimate_pair_exposure, estimate_pair_policy
        profile = self._policy_profile()
        pair = estimate_pair_policy(take_profit=take_profit, stop_loss=stop_loss,
            open_order_count=exposure.open_order_count, position_if_both=both, profile=profile)
        pair_exposure = estimate_pair_exposure(take_profit=take_profit, stop_loss=stop_loss, pair=pair,
            exposure=exposure, account_risk=account_risk, quantity=request.quantity, position_if_both=both, profile=profile,
            max_observation_age_seconds=self._settings.risk_account_observation_max_age_seconds)
        return OcaPairRiskPreviewResponse(account=accounts[0], con_id=exposure.con_id,
            combined_estimated_notional_base=pair.combined_notional, estimate_base_currency=pair.base_currency,
            pair_approval_may_be_required=pair.approval_may_be_required,
            combined_estimated_position_base=pair_exposure.position_base,
            estimated_pair_concentration_percent=pair_exposure.concentration_percent,
            estimated_pair_gross_proxy_base=pair_exposure.gross_proxy_base,
            partial_pair_policy_blockers=pair.blockers + pair_exposure.blockers,
            observed_position=position, observed_open_sell_quantity=open_sells, quantity_per_leg=request.quantity,
            both_legs_and_observed_sells_position=projected, potential_short_quantity=short,
            take_profit_guardrails=take_profit, stop_loss_guardrails=stop_loss, observed_at=datetime.now(UTC))

    async def submit_position_exit_oca(self, request: PositionExitOcaRequest) -> OrderSubmissionResponse:
        async with self._runtime.execution_lock:
            with execution_guard.hold("submit_position_exit_oca"):
                binding = await self._capture_paper_order_binding()
                replay = submission_journal.replay("oca", request, account=binding[1])
                if replay is not None:
                    return replay
                return await self._submit_position_exit_oca_locked(request, _binding=binding)

    async def _submit_position_exit_oca_locked(self, request: PositionExitOcaRequest, *, _binding: tuple[int, str] | None = None) -> OrderSubmissionResponse:
        if self._settings.ib_target_mode != "paper" or self._client.connected_mode == "live":
            raise TradingValidationError("OCA submission requires an explicit paper target until broker session and account verification is implemented; use the broker UI to manage live positions")
        mandate_id = request.approval_mandate_id
        if not mandate_id:
            raise TradingValidationError("OCA submission is blocked without a pair-specific approval mandate")
        account_value_execution_gate.require_verified_account_values()
        if not self._settings.allow_paper_orders:
            raise TradingValidationError("Order submission is disabled by configuration")
        self._assert_live_order_submission_allowed()
        if self._settings.ib_read_only:
            raise TradingValidationError(
                "Broker connection is configured read-only; side-effecting order submission is blocked"
            )
        if request.take_profit_price <= request.stop_loss_price:
            raise TradingValidationError("Long OCA exit requires take_profit_price above stop_loss_price")

        binding = _binding if _binding is not None else await self._capture_paper_order_binding()
        exposure = await self.get_symbol_exposure(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            exchange=request.exchange,
            currency=request.currency,
            primary_exchange=request.primary_exchange,
        )
        if not exposure.con_id:
            raise TradingValidationError("OCA position requires a qualified broker contract ID")
        if exposure.current_position <= 0:
            raise TradingValidationError(
                "Position exit OCA currently supports reducing an existing long position only"
            )
        if request.quantity > exposure.current_position:
            raise TradingValidationError(
                "Requested OCA exit quantity "
                f"{request.quantity} exceeds current long position size {exposure.current_position}"
            )
        if exposure.open_sell_quantity > 0:
            raise TradingValidationError(
                "Cannot submit OCA exit while open sell orders already exist for this symbol; cancel or replace them first"
            )
        from app.services.oca_approval_scope import validated_scope
        approved_scope = validated_scope(
            self._approval_mandate_record(mandate_id).request_context.get("oca_scope"))
        if (approved_scope.target_mode != "paper" or approved_scope.account != binding[1]
                or approved_scope.con_id != exposure.con_id):
            raise TradingValidationError("OCA exposure does not match the approved Paper contract and account")

        async with self._runtime.idempotency_lock:
            if request.client_request_id and request.client_request_id in self._runtime.pending_request_ids:
                raise TradingValidationError(
                    f"A submission with client_request_id={request.client_request_id} is already in progress"
                )
            if request.client_request_id:
                self._runtime.pending_request_ids.add(request.client_request_id)

        try:
            replay = await self._prepare_oca_pair_intent(
                mandate_id=mandate_id, request=request, binding=binding)
            if replay is not None:
                return replay
            reference = submission_journal.broker_reference("oca", request)
            if reference is None:
                raise TradingValidationError("Missing broker correlation reference")
            from app.services.oca_safety import prepared_oca_submission
            try:
                with prepared_oca_submission(request, account=binding[1], binding=binding, contract_id=exposure.con_id):
                    async with self._request_lock:
                        with PaperAcknowledgements(self._client, binding) as ack:
                            oca_group, take_profit_trade, stop_loss_trade = await self._client.place_position_exit_oca(
                                instrument_type=request.instrument_type,
                                symbol=request.symbol,
                                quantity=request.quantity,
                                exchange=request.exchange,
                                currency=request.currency,
                                primary_exchange=request.primary_exchange,
                                take_profit_price=request.take_profit_price,
                                stop_loss_price=request.stop_loss_price,
                                time_in_force=request.time_in_force,
                                expected_binding=binding,
                                expected_con_id=exposure.con_id,
                                broker_reference=reference,
                            )
                            await ack.wait([take_profit_trade, stop_loss_trade], exposure.con_id, reference,
                                           self._settings.ib_request_timeout_seconds)
            except BaseException as error:
                from app.services import oca_leg_journal
                if oca_leg_journal.no_attempts(request, account=binding[1]):
                    submission_journal.record_pre_send_rejection(
                        "oca", request, account=binding[1], reason="oca_pair_rejected_before_send")
                    if not isinstance(error, Exception):
                        raise
                    raise TradingValidationError(
                        "OCA request was rejected before either leg was sent"
                    ) from None
                if not isinstance(error, Exception):
                    raise
                raise TradingValidationError(
                    "OCA submission outcome is unresolved; reconcile both broker references before retrying"
                ) from None
            order_id = f"{take_profit_trade.order.orderId}:{stop_loss_trade.order.orderId}"
            status = f"{take_profit_trade.orderStatus.status}/{stop_loss_trade.orderStatus.status}"
            response = OrderSubmissionResponse(
                instrument_type=request.instrument_type,
                order_id=order_id,
                status=status,
                broker_account=binding[1],
                broker_contract_id=exposure.con_id,
                symbol=request.symbol,
                action="SELL",
                quantity=request.quantity,
                order_type="OCA",
                limit_price=request.take_profit_price,
                stop_price=request.stop_loss_price,
                take_profit_price=request.take_profit_price,
                time_in_force=request.time_in_force,
                client_request_id=request.client_request_id,
                idempotent_replay=False,
            )
            submission_journal.complete("oca", request, response)
            await self._write_audit_event(
                "position_exit_oca_submitted",
                {
                    "symbol": request.symbol,
                    "order_id": order_id,
                    "oca_group": oca_group,
                    "take_profit_order_id": str(take_profit_trade.order.orderId),
                    "stop_loss_order_id": str(stop_loss_trade.order.orderId),
                    "response": response.model_dump(),
                    "requester": request.requester,
                    "request_source": request.request_source,
                    "agent_id": request.agent_id,
                    "run_id": request.run_id,
                    "strategy_id": request.strategy_id,
                    "client_request_id": request.client_request_id,
                },
            )
            self._record_order_lifecycle_from_submission(response, "position_exit_oca_submitted")
            return response
        finally:
            if request.client_request_id:
                async with self._runtime.idempotency_lock:
                    self._runtime.pending_request_ids.discard(request.client_request_id)

    async def preview_order(self, request: OrderPreviewRequest) -> OrderPreviewResponse:
        guardrails = await self.get_execution_guardrails(request)
        warnings = list(guardrails.warnings) + list(guardrails.blockers)
        return OrderPreviewResponse(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            action=request.action,
            quantity=request.quantity,
            order_type=request.order_type,
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            take_profit_price=request.take_profit_price,
            entry_limit_price=request.entry_limit_price,
            time_in_force=request.time_in_force,
            warnings=warnings,
            eligible_for_submission=(guardrails.policy_decision == "allowed" and self._settings.allow_paper_orders),
        )

    async def submit_order(self, request: OrderPreviewRequest) -> OrderSubmissionResponse:
        async with self._runtime.execution_lock:
            with execution_guard.hold("submit_order"):
                binding = await self._capture_paper_order_binding()
                replay = submission_journal.replay("order", request, account=binding[1])
                if replay is not None:
                    return replay
                return await self._submit_order_locked(request, _binding=binding, _journal_operation="order", _journal_request=request)

    async def _submit_order_locked(self, request: OrderPreviewRequest, *, _binding: tuple[int, str] | None = None,
                           _expected_con_id: int | None = None, _journal_operation: str,
                           _journal_request: BaseModel) -> OrderSubmissionResponse:
        if not self._settings.allow_paper_orders:
            raise TradingValidationError("Order submission is disabled by configuration")
        self._assert_live_order_submission_allowed()
        # Independent defense at the order boundary, before approval or journal
        # writes, even if an upstream guardrail implementation is bypassed.
        account_value_execution_gate.require_verified_account_values()

        async with self._runtime.idempotency_lock:
            if request.client_request_id and request.client_request_id in self._runtime.pending_request_ids:
                raise TradingValidationError(
                    f"A submission with client_request_id={request.client_request_id} is already in progress"
                )
            if request.client_request_id:
                self._runtime.pending_request_ids.add(request.client_request_id)

        try:
            binding = _binding if _binding is not None else await self._capture_paper_order_binding()
            guardrails = await self.get_execution_guardrails(request, expected_account=binding[1])
            if guardrails.policy_decision == "blocked":
                raise TradingValidationError("; ".join(guardrails.blockers) or "Order blocked by guardrails")
            if not guardrails.con_id or (_expected_con_id is not None and guardrails.con_id != _expected_con_id):
                raise TradingValidationError("Risk-checked contract does not match the position contract")
            from app.services.risk.account_observation_deadline import require_recent_account_observation
            if guardrails.account_summary_source != "request_scoped":
                raise TradingValidationError("Request-scoped account observation is required for submission")
            require_recent_account_observation(guardrails.account_summary_observed_at,
                                               self._settings.risk_account_observation_max_age_seconds)
            fx_quote_times = tuple((quote.session_generation, quote.bid_received_at, quote.ask_received_at)
                                   for quote in getattr(guardrails, "other_open_order_fx_quotes", ()))
            if getattr(guardrails, "fx_conversion_source", None) == "live_paper_quote":
                generation = getattr(guardrails, "fx_conversion_session_generation", None)
                if type(generation) is not int or generation <= 0:
                    raise TradingValidationError("Cross-currency quote evidence lacks a valid broker session generation")
                if generation != binding[0]:
                    raise TradingValidationError("Cross-currency quote evidence belongs to a different broker session")
                fx_quote_times += ((generation, guardrails.fx_conversion_bid_received_at,
                                    guardrails.fx_conversion_ask_received_at),)
            if guardrails.policy_decision == "allowed_with_approval":
                mandate = await self._consume_matching_approval_mandate(
                    request, guardrails, journal_operation=_journal_operation,
                    journal_request=_journal_request, account=binding[1])
                if mandate is None:
                    raise TradingValidationError("Order requires approval before submission")
                replay = None
            else:
                replay = submission_journal.begin(_journal_operation, _journal_request, account=binding[1])
            if replay is not None:
                return replay
            reference = submission_journal.broker_reference(_journal_operation, _journal_request)
            if reference is None:
                raise TradingValidationError("Missing broker correlation reference")
            try:
                submission = await self._submit_normalized_order(request, binding, guardrails.con_id, reference,
                    market_quote_times=(guardrails.bid_received_at, guardrails.ask_received_at) if request.order_type == "MKT" else None,
                    account_observed_at=guardrails.account_summary_observed_at,
                    **({"fx_quote_times": fx_quote_times} if fx_quote_times else {}))
            except PreSendQuoteRejected:
                # This exception is emitted solely by the synchronous quote
                # check before the single MKT placeOrder side effect.
                if request.order_type != "MKT":
                    raise
                execution_guard.assert_owned()
                submission_journal.record_pre_send_rejection(_journal_operation, _journal_request, account=binding[1],
                                                             reason="quote_rejected_before_send")
                raise
            except PreSendAccountObservationRejected:
                # Raised only before the first placeOrder invocation, including bracket orders.
                execution_guard.assert_owned()
                submission_journal.record_pre_send_rejection(_journal_operation, _journal_request, account=binding[1],
                                                             reason="account_observation_rejected_before_send")
                raise
            except PreSendFxObservationRejected:
                execution_guard.assert_owned()
                submission_journal.record_pre_send_rejection(_journal_operation, _journal_request, account=binding[1],
                                                             reason="fx_observation_rejected_before_send")
                raise
            submission_journal.complete(_journal_operation, _journal_request, submission)
            await self._write_audit_event(
                "order_submitted",
                {
                    **self._audit_context_from_request(request),
                    "client_request_id": request.client_request_id,
                    "response": submission.model_dump(),
                },
            )
            self._record_order_lifecycle_from_submission(submission, "order_submitted")
            return submission
        finally:
            if request.client_request_id:
                async with self._runtime.idempotency_lock:
                    self._runtime.pending_request_ids.discard(request.client_request_id)

    async def create_approval_mandate(self, request: ApprovalMandateRequest) -> ApprovalMandateResponse:
        if request.target_mode not in {"paper", "live"} or self._settings.ib_target_mode != request.target_mode:
            raise TradingValidationError("Approval mandate requires an explicit target matching the configured broker mode")
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            mode = self._client.connected_mode
        if len(accounts) != 1 or not accounts[0] or mode != request.target_mode or generation is None or not self._client.is_connected():
            raise TradingValidationError("Approval mandate requires one account on a verified broker session")
        account_risk = await self.get_account_risk_snapshot()
        async with self._request_lock:
            accounts_after = list(await self._client.managed_accounts())
            if (not self._client.is_connected() or accounts_after != accounts or self._client.connected_mode != mode
                    or getattr(self._client, "_session_generation", None) != generation):
                raise TradingValidationError("Broker session changed during approval mandate creation")
        if (account_risk.account != accounts[0] or not account_risk.base_currency
                or account_risk.base_currency == "BASE"):
            raise TradingValidationError("Approval mandate requires the verified account and base currency")
        now = datetime.now(UTC)
        expires_at = now + timedelta(
            seconds=request.expires_in_seconds if request.expires_in_seconds is not None else self._settings.approval_ttl_seconds
        )
        mandate = ApprovalMandate(
            mandate_id=str(uuid4()),
            status="pending",
            created_at=now,
            expires_at=expires_at,
            instrument_type=request.instrument_type,
            target_mode=request.target_mode,
            symbols=[symbol.upper() for symbol in request.symbols],
            actions=[action.upper() for action in request.actions],
            max_order_notional=request.max_order_notional,
            max_uses=request.max_uses,
            uses_consumed=0,
            requester=request.requester,
            request_context={
                "requester": request.requester,
                "request_source": request.request_source,
                "agent_id": request.agent_id,
                "run_id": request.run_id,
                "strategy_id": request.strategy_id,
                "risk_account": account_risk.account,
                "risk_currency": account_risk.base_currency,
                "contract_ids": list(request.contract_ids),
            },
        )
        async with self._runtime.approval_lock:
            with database.atomic("IMMEDIATE"):
                if ApprovalMandateStore.get_or_none(ApprovalMandateStore.mandate_id == mandate.mandate_id):
                    raise TradingValidationError("Approval mandate ID already exists")
                self._persist_approval_mandate(mandate)
                self._insert_audit_event("approval_mandate_created", {
                    **mandate.request_context,
                    "mandate_id": mandate.mandate_id,
                    "target_mode": mandate.target_mode,
                    "max_order_notional": mandate.max_order_notional,
                    "max_uses": mandate.max_uses,
                })
            self._runtime.approval_mandates[mandate.mandate_id] = mandate
        return self._approval_mandate_response(mandate)

    @staticmethod
    def _assert_oca_pair_preview(order: PositionExitOcaRequest, preview: OcaPairRiskPreviewResponse, account: str) -> None:
        legs = (preview.take_profit_guardrails, preview.stop_loss_guardrails)
        if (preview.account != account or preview.con_id <= 0 or preview.quantity_per_leg != order.quantity
                or preview.partial_pair_policy_blockers or preview.pair_approval_may_be_required is None
                or preview.combined_estimated_notional_base is None or preview.estimate_base_currency is None
                or preview.combined_estimated_position_base is None or preview.estimated_pair_concentration_percent is None
                or preview.estimated_pair_gross_proxy_base is None or preview.authorizes_execution
                or any(not math.isfinite(value) or value < 0 for value in (
                    preview.combined_estimated_position_base, preview.estimated_pair_concentration_percent,
                    preview.estimated_pair_gross_proxy_base))
                or preview.pair_approval_verified or preview.observed_at.tzinfo is None
                or preview.observed_at.utcoffset() is None
                or any(leg.account != account or leg.con_id != preview.con_id or leg.action != "SELL"
                       or leg.quantity != order.quantity or not leg.allowed
                       or leg.policy_decision not in {"allowed", "allowed_with_approval"}
                       or leg.base_currency != preview.estimate_base_currency
                       or leg.estimated_notional_base is None or not math.isfinite(leg.estimated_notional_base)
                       or leg.estimated_notional_base <= 0 for leg in legs)
                or preview.combined_estimated_notional_base != 2 * max(leg.estimated_notional_base for leg in legs)
                or legs[0].order_type != "LMT" or legs[0].limit_price != order.take_profit_price
                or legs[1].order_type != "STP" or legs[1].stop_price != order.stop_loss_price):
            raise TradingValidationError("OCA pair preview is incomplete, blocked or inconsistent")

    async def create_oca_pair_approval_mandate(self, request: OcaPairApprovalRequest) -> ApprovalMandateResponse:
        """Create a reviewable one-use pair scope; this cannot authorize execution."""
        from app.services.oca_approval_scope import fingerprint
        # Freeze and revalidate a private copy before any await so a caller
        # cannot change the approved terms while the preview is in flight.
        frozen = OcaPairApprovalRequest.model_validate(request.model_dump())
        order = frozen.order
        _, order_fingerprint = submission_journal._identity("oca", order)
        if self._settings.ib_target_mode != "paper":
            raise TradingValidationError("OCA approval requests require an explicit paper target")
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            mode = self._client.connected_mode
            if (len(accounts) != 1 or not isinstance(accounts[0], str) or not accounts[0].startswith("DU")
                    or mode != "paper" or not self._client.is_connected()):
                raise TradingValidationError("OCA approval requests require one Paper account on a stable session")
        preview = await self.preview_position_exit_oca(order)
        self._assert_oca_pair_preview(order, preview, accounts[0])
        try:
            scope = OcaPairApprovalScope(scope_version=2, order_fingerprint=order_fingerprint,
                account=accounts[0], base_currency=preview.estimate_base_currency,
                con_id=preview.con_id, instrument_type=order.instrument_type, symbol=order.symbol,
                exchange=order.exchange, currency=order.currency, primary_exchange=order.primary_exchange,
                quantity=order.quantity, take_profit_price=order.take_profit_price, stop_loss_price=order.stop_loss_price,
                time_in_force=order.time_in_force, client_request_id=order.client_request_id,
                requester=order.requester, request_source=order.request_source, agent_id=order.agent_id,
                run_id=order.run_id, strategy_id=order.strategy_id,
                estimated_combined_notional_base=preview.combined_estimated_notional_base,
                estimated_position_base=preview.combined_estimated_position_base,
                estimated_concentration_percent=preview.estimated_pair_concentration_percent,
                estimated_gross_proxy_base=preview.estimated_pair_gross_proxy_base,
                preview_observed_at=preview.observed_at, fingerprint="0" * 64)
            scope = scope.model_copy(update={"fingerprint": fingerprint(scope)})
            from app.services.oca_approval_scope import validated_scope
            scope = validated_scope(scope.model_dump(mode="json"))
        except (TypeError, ValueError):
            raise TradingValidationError("OCA approval scope is invalid") from None
        async with self._runtime.approval_lock:
            async with self._request_lock:
                accounts_after = list(await self._client.managed_accounts())
                age = (datetime.now(UTC) - preview.observed_at.astimezone(UTC)).total_seconds()
                if (not self._client.is_connected() or self._client._session_generation != generation
                        or self._client.connected_mode != mode or accounts_after != accounts
                        or not math.isfinite(age) or age < 0 or age > self._settings.risk_account_observation_max_age_seconds):
                    raise TradingValidationError("Broker session or OCA preview changed before approval request")
                now = datetime.now(UTC)
                expires = now + timedelta(seconds=frozen.expires_in_seconds or min(self._settings.approval_ttl_seconds, 3600))
                mandate = ApprovalMandate(mandate_id=str(uuid4()), status="pending", created_at=now, expires_at=expires,
                    instrument_type=order.instrument_type, target_mode="paper", symbols=[order.symbol.upper()],
                    actions=["SELL"], max_order_notional=scope.estimated_combined_notional_base,
                    max_uses=1, uses_consumed=0, requester=order.requester, policy_decision="oca_pair_only",
                    request_context={"scope_kind": "oca_pair", "risk_account": scope.account,
                        "risk_currency": scope.base_currency, "contract_ids": [scope.con_id],
                        "oca_scope": scope.model_dump(mode="json"), "requester": order.requester,
                        "request_source": order.request_source, "agent_id": order.agent_id,
                        "run_id": order.run_id, "strategy_id": order.strategy_id})
                with database.atomic("IMMEDIATE"):
                    duplicate = database.execute_sql("""SELECT 1 FROM approval_mandate
                        WHERE policy_decision = ? AND json_extract(request_context_json, '$.oca_scope.client_request_id') = ?
                        LIMIT 1""", ("oca_pair_only", scope.client_request_id)).fetchone()
                    if (duplicate or SubmissionIntent.get_or_none(SubmissionIntent.request_id == scope.client_request_id)
                            or IdempotencyRecord.get_or_none(IdempotencyRecord.client_request_id == scope.client_request_id)):
                        raise TradingValidationError("This client_request_id has already been used")
                    self._persist_approval_mandate(mandate)
                    self._insert_audit_event("oca_pair_approval_mandate_created", {
                        **mandate.request_context, "mandate_id": mandate.mandate_id, "target_mode": "paper",
                        "max_order_notional": mandate.max_order_notional, "max_uses": 1,
                    })
                self._runtime.approval_mandates[mandate.mandate_id] = mandate
        return self._approval_mandate_response(mandate)

    async def _prepare_oca_pair_intent(self, *, mandate_id: str, request: PositionExitOcaRequest,
                                       binding: tuple[int, str]) -> OrderSubmissionResponse | None:
        """Atomically consume pair approval and persist intent and planned legs."""
        from app.services.oca_approval_scope import validated_scope
        order = PositionExitOcaRequest.model_validate(request.model_dump())
        _, request_fingerprint = submission_journal._identity("oca", order)
        if (self._settings.ib_target_mode != "paper" or self._settings.ib_read_only
                or not self._settings.allow_paper_orders or self._client.connected_mode != "paper"):
            raise TradingValidationError("OCA intent preparation requires an enabled Paper binding")
        execution_guard.assert_owned()
        if self._client._paper_order_binding() != binding:
            raise TradingValidationError("Broker binding changed before OCA intent preparation")

        def scope_for(mandate: ApprovalMandate) -> OcaPairApprovalScope:
            if mandate.policy_decision != "oca_pair_only" or mandate.request_context.get("scope_kind") != "oca_pair":
                raise TradingValidationError("A pair-specific OCA mandate is required")
            scope = validated_scope(mandate.request_context.get("oca_scope"))
            if (scope.scope_version != 2 or not scope.order_fingerprint
                    or not hmac.compare_digest(scope.order_fingerprint, request_fingerprint)
                    or scope.account != binding[1] or scope.target_mode != "paper"):
                raise TradingValidationError("OCA request does not match the complete approved pair scope")
            return scope

        # Completed responses may be replayed without consuming an approval or
        # collecting a new quote. The journal checks account and request identity.
        scope_for(self._approval_mandate_record(mandate_id))
        replay = submission_journal.replay("oca", order, account=binding[1])
        if replay is not None:
            execution_guard.assert_owned()
            if self._client._paper_order_binding() != binding:
                raise TradingValidationError("Broker binding changed during OCA replay")
            return replay

        preview = OcaPairRiskPreviewResponse.model_validate((await self.preview_position_exit_oca(order)).model_dump())
        self._assert_oca_pair_preview(order, preview, binding[1])
        async with self._runtime.approval_lock:
            execution_guard.assert_owned()
            if self._client._paper_order_binding() != binding:
                raise TradingValidationError("Broker binding changed during OCA risk observation")
            age = (datetime.now(UTC) - preview.observed_at.astimezone(UTC)).total_seconds()
            if not math.isfinite(age) or age < 0 or age > self._settings.risk_account_observation_max_age_seconds:
                raise TradingValidationError("OCA preview is stale or in the future")
            with database.atomic("IMMEDIATE"):
                mandate = self._approval_mandate_record(mandate_id)
                scope = scope_for(mandate)
                if mandate.status != "approved" or mandate.uses_consumed != 0 or mandate.max_uses != 1:
                    raise TradingValidationError("An unused, unexpired approved pair mandate is required")
                if (preview.con_id != scope.con_id or preview.estimate_base_currency != scope.base_currency
                        or preview.combined_estimated_notional_base > scope.estimated_combined_notional_base
                        or preview.combined_estimated_position_base > scope.estimated_position_base
                        or preview.estimated_pair_concentration_percent > scope.estimated_concentration_percent
                        or preview.estimated_pair_gross_proxy_base > scope.estimated_gross_proxy_base):
                    raise TradingValidationError("Current OCA risk exceeds or differs from the approved scope")
                # These records commit together; there is no broker I/O
                # or await in this transaction.
                mandate.uses_consumed = 1
                mandate.status = "consumed"
                self._persist_approval_mandate(mandate)
                self._insert_audit_event("oca_pair_approval_mandate_consumed", {
                    "mandate_id": mandate.mandate_id, "client_request_id": order.client_request_id,
                    "scope_fingerprint": scope.fingerprint, "status": "consumed",
                })
                replay = submission_journal.begin("oca", order, account=binding[1])
                if replay is not None:
                    raise TradingValidationError("OCA submission changed during intent preparation")
                from app.services import oca_leg_journal
                oca_leg_journal.initialize(order, account=binding[1])
                execution_guard.assert_owned()
                if self._client._paper_order_binding() != binding:
                    raise TradingValidationError("Broker binding changed during OCA intent preparation")
            self._runtime.approval_mandates[mandate.mandate_id] = mandate
        return None

    async def get_approval_mandate(self, mandate_id: str) -> ApprovalMandateResponse:
        return self._approval_mandate_response(self._approval_mandate_record(mandate_id))

    async def approve_mandate(self, mandate_id: str, decision: ApprovalDecisionRequest) -> ApprovalMandateResponse:
        async with self._runtime.approval_lock:
            with database.atomic("IMMEDIATE"):
                mandate = self._approval_mandate_record(mandate_id)
                self._assert_mandate_pending(mandate)
                mandate.status = "approved"
                mandate.note = decision.note
                mandate.approved_by = decision.actor
                self._persist_approval_mandate(mandate)
                self._insert_audit_event("approval_mandate_approved", {
                    "mandate_id": mandate_id, "actor": decision.actor, "note": decision.note,
                })
            self._runtime.approval_mandates[mandate_id] = mandate
        return self._approval_mandate_response(mandate)

    async def reject_mandate(self, mandate_id: str, decision: ApprovalDecisionRequest) -> ApprovalMandateResponse:
        async with self._runtime.approval_lock:
            with database.atomic("IMMEDIATE"):
                mandate = self._approval_mandate_record(mandate_id)
                self._assert_mandate_pending(mandate)
                mandate.status = "rejected"
                mandate.note = decision.note
                mandate.approved_by = decision.actor
                self._persist_approval_mandate(mandate)
                self._insert_audit_event("approval_mandate_rejected", {
                    "mandate_id": mandate_id, "actor": decision.actor, "note": decision.note,
                })
            self._runtime.approval_mandates[mandate_id] = mandate
        return self._approval_mandate_response(mandate)

    async def revoke_mandate(self, mandate_id: str, decision: ApprovalDecisionRequest) -> ApprovalMandateResponse:
        async with self._runtime.approval_lock:
            with database.atomic("IMMEDIATE"):
                mandate = self._approval_mandate_record(mandate_id)
                if mandate.status not in {"approved", "pending"}:
                    raise TradingValidationError(f"Approval mandate cannot be revoked from status={mandate.status}")
                mandate.status = "revoked"
                mandate.note = decision.note
                mandate.approved_by = decision.actor
                self._persist_approval_mandate(mandate)
                self._insert_audit_event("approval_mandate_revoked", {
                    "mandate_id": mandate_id, "actor": decision.actor, "note": decision.note,
                })
            self._runtime.approval_mandates[mandate_id] = mandate
        return self._approval_mandate_response(mandate)

    @staticmethod
    def _cancellation_identity(trade) -> dict[str, object]:
        """Preserve visible broker identity without inventing missing fields."""
        order, contract = trade.order, trade.contract
        return {"broker_account": getattr(order, "account", None),
                "broker_client_id": getattr(order, "clientId", None),
                "broker_perm_id": getattr(order, "permId", None),
                "broker_contract_id": getattr(contract, "conId", None),
                "broker_sec_type": getattr(contract, "secType", None)}

    async def cancel_order(self, order_id: str) -> OrderCancellationResponse:
        try:
            numeric_id = int(order_id)
            if numeric_id <= 0:
                raise ValueError("Order ID must be positive")
            async with self._runtime.execution_lock:
                with execution_guard.hold("cancel_order"):
                    binding = await self._capture_paper_order_binding()
                    async with self._request_lock:
                        trade = (await self._client.cancel_paper_orders(binding=binding, order_id=numeric_id))[0]
        except ValueError as exc:
            raise TradingValidationError(str(exc)) from exc
        status = str(trade.orderStatus.status)
        self._audit_logger.info("order_cancel_requested")
        await self._write_audit_event(
            "order_cancel_requested",
            {"order_id": order_id, "status": status},
        )
        self._record_order_lifecycle(
            order_id=order_id,
            source_event_type="order_cancel_requested",
            symbol=trade.contract.symbol,
            action=trade.order.action,
            order_type=trade.order.orderType,
            quantity=float(trade.order.totalQuantity),
            limit_price=self._normalize_optional_float(getattr(trade.order, "lmtPrice", None)),
            stop_price=self._normalize_optional_float(getattr(trade.order, "auxPrice", None)),
            time_in_force=str(getattr(trade.order, "tif", "DAY")),
            latest_status=status,
            payload={"order_id": order_id, "status": status,
                     **self._cancellation_identity(trade)},
        )
        return OrderCancellationResponse(order_id=order_id, status=status)

    async def cancel_all_open_orders(self) -> CancelAllOrdersResponse:
        async with self._runtime.execution_lock:
            with execution_guard.hold("cancel_all_open_orders"):
                binding = await self._capture_paper_order_binding()
                async with self._request_lock:
                    trades = await self._client.cancel_paper_orders(binding=binding)
                requested_ids: list[str] = []
                for trade in trades:
                    order_id = str(trade.order.orderId)
                    requested_ids.append(order_id)
                    self._record_order_lifecycle(
                        order_id=order_id,
                        source_event_type="orders_cancel_requested",
                        symbol=trade.contract.symbol,
                        action=trade.order.action,
                        order_type=trade.order.orderType,
                        quantity=float(trade.order.totalQuantity),
                        limit_price=self._normalize_optional_float(getattr(trade.order, "lmtPrice", None)),
                        stop_price=self._normalize_optional_float(getattr(trade.order, "auxPrice", None)),
                        time_in_force=str(getattr(trade.order, "tif", "DAY")),
                        latest_status="PendingCancel",
                        payload={"order_id": order_id, "status": "PendingCancel",
                                 **self._cancellation_identity(trade)},
                    )

        self._audit_logger.info("orders_cancel_requested count=%s", len(requested_ids))
        await self._write_audit_event(
            "orders_cancel_requested",
            {"count": len(requested_ids), "requested_order_ids": requested_ids},
        )
        return CancelAllOrdersResponse(requested_order_ids=requested_ids, count=len(requested_ids))

    async def flatten_all_positions(self) -> list[OrderSubmissionResponse]:
        positions = await self.get_positions()
        actionable = []
        identities = set()
        for position in positions:
            quantity = self._normalize_optional_float(position.position)
            if quantity is None:
                raise TradingValidationError("Cannot flatten: position quantity is invalid")
            if quantity == 0:
                continue
            if not position.account or not position.account.strip() or not position.con_id or position.con_id <= 0:
                raise TradingValidationError("Cannot flatten: position account or contract ID is missing")
            identity = (position.account, position.con_id)
            if identity in identities:
                raise TradingValidationError("Cannot flatten: duplicate position identity")
            identities.add(identity)
            actionable.append(position)
        if actionable:
            binding = await self._capture_paper_order_binding()
            if any(position.account != binding[1] for position in actionable):
                raise TradingValidationError("Cannot flatten positions outside the verified paper account")
        submissions: list[OrderSubmissionResponse] = []
        for position in actionable:
            try:
                submissions.append(
                    await self.close_symbol_position(
                        ClosePositionRequest(
                            instrument_type=position.instrument_type,
                            symbol=position.symbol,
                            exchange=position.exchange or "SMART",
                            currency=position.currency,
                            primary_exchange=position.primary_exchange,
                            time_in_force="DAY",
                            client_request_id=f"flatten-{position.symbol}-{uuid4()}",
                        ),
                        expected_contract_id=position.con_id,
                        expected_account=position.account,
                    )
                )
            except Exception as exc:
                raise TradingValidationError(
                    "Flatten did not complete; close requests may have been submitted. "
                    "Inspect broker orders and positions before retrying."
                ) from exc
        try:
            await self._write_audit_event(
                "position_close_requests_submitted",
                {"count": len(submissions), "order_ids": [item.order_id for item in submissions]},
            )
        except Exception as exc:
            raise TradingValidationError(
                "Flatten audit failed; close requests may have been submitted. "
                "Inspect broker orders and positions before retrying."
            ) from exc
        return submissions

    async def close_symbol_position(self, request: ClosePositionRequest, *, expected_contract_id: int | None = None,
                                    expected_account: str | None = None) -> OrderSubmissionResponse:
        async with self._runtime.execution_lock:
            with execution_guard.hold("close_symbol_position"):
                binding = await self._capture_paper_order_binding()
                replay = submission_journal.replay("close", request, account=binding[1])
                if replay is not None:
                    if expected_contract_id is not None or expected_account is not None:
                        raise TradingValidationError("Cannot verify a prior close replay against a bulk position identity")
                    return replay
                if expected_contract_id is None and expected_account is None:
                    return await self._close_symbol_position_locked(request, _binding=binding)
                return await self._close_symbol_position_locked(request, expected_contract_id=expected_contract_id,
                                                                expected_account=expected_account, _binding=binding)

    async def _close_symbol_position_locked(self, request: ClosePositionRequest, *, expected_contract_id: int | None = None,
                                            expected_account: str | None = None, _binding: tuple[int, str] | None = None) -> OrderSubmissionResponse:
        binding = _binding if _binding is not None else await self._capture_paper_order_binding()
        if expected_account is not None and binding[1] != expected_account:
            raise TradingValidationError("Position close account differs from the observed position account")
        exposure = await self.get_symbol_exposure(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            exchange=request.exchange,
            currency=request.currency,
            primary_exchange=request.primary_exchange,
        )
        if not exposure.con_id:
            raise TradingValidationError("Position close requires a qualified broker contract ID")
        if expected_contract_id is not None and exposure.con_id != expected_contract_id:
            raise TradingValidationError("Position close contract differs from the observed position contract")
        if math.isclose(exposure.current_position, 0.0):
            raise TradingValidationError("No open position exists for this symbol")
        if exposure.has_open_orders:
            raise TradingValidationError("Cannot close position while open orders already exist for this symbol")

        snapshot = await self.get_instrument_snapshot(
            InstrumentContractSpec(
                instrument_type=request.instrument_type,
                symbol=request.symbol,
                exchange=request.exchange,
                currency=request.currency,
                primary_exchange=request.primary_exchange,
            )
        )
        if not snapshot.has_two_sided_market:
            raise TradingValidationError("Cannot derive a safe close price because bid/ask market is incomplete")
        if snapshot.con_id != exposure.con_id:
            raise TradingValidationError("Close quote contract does not match the position contract")

        action = "SELL" if exposure.current_position > 0 else "BUY"
        quantity = abs(exposure.current_position)
        limit_price = snapshot.bid if action == "SELL" else snapshot.ask
        if limit_price is None:
            raise TradingValidationError("Cannot derive a safe close limit price from the current market snapshot")

        close_request = OrderPreviewRequest(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            action=action,
            quantity=quantity,
            position_intent="reduce",
            exchange=request.exchange,
            currency=request.currency,
            primary_exchange=request.primary_exchange,
            order_type="LMT",
            limit_price=limit_price,
            time_in_force=request.time_in_force,
            requester=request.requester or "system:close_symbol_position",
            request_source=request.request_source,
            agent_id=request.agent_id,
            run_id=request.run_id,
            strategy_id=request.strategy_id,
            client_request_id=request.client_request_id,
        )
        submission = await self._submit_order_locked(close_request, _binding=binding, _expected_con_id=exposure.con_id,
                                                     _journal_operation="close", _journal_request=request)
        await self._write_audit_event(
            "position_close_requested",
            {
                **self._audit_context_from_request(close_request),
                "symbol": request.symbol,
                "action": action,
                "quantity": quantity,
                "limit_price": limit_price,
                "client_request_id": request.client_request_id,
                "response": submission.model_dump(),
            },
        )
        return submission

    def _normalize_open_position_request(self, request: OpenPositionRequest) -> OrderPreviewRequest:
        action = "BUY" if request.side == "long" else "SELL"
        position_intent = "auto" if request.side == "long" else "open_short"

        if request.entry_order_type == "BRACKET":
            if request.entry_limit_price is None or request.take_profit_price is None or request.stop_price is None:
                raise TradingValidationError(
                    "BRACKET open_position requires entry_limit_price, take_profit_price, and stop_price"
                )
        elif (request.take_profit_price is not None or request.stop_price is not None) and request.entry_order_type != "BRACKET":
            raise TradingValidationError(
                "Attached stop-loss/take-profit for open_position is only supported through BRACKET orders"
            )

        return OrderPreviewRequest(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            action=action,
            quantity=request.quantity,
            position_intent=position_intent,
            exchange=request.exchange,
            currency=request.currency,
            primary_exchange=request.primary_exchange,
            order_type=request.entry_order_type,
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            take_profit_price=request.take_profit_price,
            entry_limit_price=request.entry_limit_price,
            time_in_force=request.time_in_force,
            requester=request.requester,
            request_source=request.request_source,
            agent_id=request.agent_id,
            run_id=request.run_id,
            strategy_id=request.strategy_id,
            approval_mode=request.approval_mode,
            client_request_id=request.client_request_id,
        )

    async def _normalize_reduce_position_request(self, request: ReducePositionRequest) -> tuple[OrderPreviewRequest, int]:
        exposure = await self.get_symbol_exposure(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            exchange=request.exchange,
            currency=request.currency,
            primary_exchange=request.primary_exchange,
        )
        if not exposure.con_id:
            raise TradingValidationError("Position reduction requires a qualified broker contract ID")
        if math.isclose(exposure.current_position, 0.0):
            raise TradingValidationError("No open position exists for this symbol")
        if request.quantity > abs(exposure.current_position):
            raise TradingValidationError(
                f"Requested reduce quantity {request.quantity} exceeds current position size {abs(exposure.current_position)}"
            )
        if exposure.has_open_orders:
            raise TradingValidationError("Cannot reduce position while open orders already exist for this symbol")

        snapshot = await self.get_instrument_snapshot(
            InstrumentContractSpec(
                instrument_type=request.instrument_type,
                symbol=request.symbol,
                exchange=request.exchange,
                currency=request.currency,
                primary_exchange=request.primary_exchange,
            )
        )
        if not snapshot.has_two_sided_market:
            raise TradingValidationError("Cannot derive a safe reduce price because bid/ask market is incomplete")
        if snapshot.con_id != exposure.con_id:
            raise TradingValidationError("Reduce quote contract does not match the position contract")

        action = "SELL" if exposure.current_position > 0 else "BUY"
        limit_price = snapshot.bid if action == "SELL" else snapshot.ask
        if limit_price is None:
            raise TradingValidationError("Cannot derive a safe reduce limit price from the current market snapshot")

        normalized = OrderPreviewRequest(
            instrument_type=request.instrument_type,
            symbol=request.symbol,
            action=action,
            quantity=request.quantity,
            position_intent="reduce",
            exchange=request.exchange,
            currency=request.currency,
            primary_exchange=request.primary_exchange,
            order_type="LMT",
            limit_price=limit_price,
            time_in_force=request.time_in_force,
            requester=request.requester or "system:reduce_position",
            request_source=request.request_source,
            agent_id=request.agent_id,
            run_id=request.run_id,
            strategy_id=request.strategy_id,
            approval_mode="policy",
            client_request_id=request.client_request_id,
        )
        return normalized, exposure.con_id


    async def preview_replacement(self, request: OrderReplaceRequest) -> ReplacementObservation:
        """Observe a proposed change without modifying the broker order."""
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if len(accounts) != 1 or not isinstance(accounts[0], str) or not accounts[0].strip():
                raise TradingValidationError("Exactly one managed account is required")
            client_id = self._settings.ib_client_id
            if type(client_id) is not int or client_id < 0:
                raise TradingValidationError("A valid API client ID is required")
            trades = await self._client.risk_open_trades()
            await self._verify_risk_session(generation, accounts, "Broker session changed during replacement observation")
            return observe_replacement(trades, accounts[0], client_id, request)

    async def replace_order(self, request: OrderReplaceRequest) -> OrderSubmissionResponse:
        raise TradingValidationError("Order replacement is blocked until broker modification acknowledgement and risk checks are verified")

    async def _capture_paper_order_binding(self) -> tuple[int, str]:
        async with self._request_lock:
            return await self._client.capture_paper_order_binding()

    async def observe_unresolved_submission(self, request_id: str) -> SubmissionBrokerObservation:
        intent = submission_journal.pending_intent(request_id)
        if not intent.account:
            raise TradingValidationError("Legacy intent lacks a recorded broker account; manual verification is required")
        async with self._request_lock:
            generation, accounts = await self._capture_risk_accounts()
            if not accounts or any(not isinstance(account, str) or not account.strip() for account in accounts) or len(set(accounts)) != len(accounts):
                raise TradingValidationError("Broker managed accounts are unavailable or ambiguous")
            if intent.account not in accounts:
                raise TradingValidationError("Recorded account is not visible in this broker session")
            trades = await self._client.risk_open_trades()
            observed, _revision_supported = await self._client.request_execution_snapshot(
                account=intent.account, include_completed_orders=True)
            fills = observed.fills if isinstance(observed, BoundedExecutions) else observed
            await self._verify_risk_session(generation, accounts,
                                            "Broker session changed or managed accounts changed while reading observations")
        # Replacements retain the original reference and need separate recovery.
        allowed = {f"{intent.broker_reference}-{index}" for index in range(3)} if intent.broker_reference else set()
        orders = [ObservedSubmissionOrder(order_id=str(trade.order.orderId), order_reference=trade.order.orderRef,
                    status=str(trade.orderStatus.status), contract_id=int(trade.contract.conId))
                  for trade in trades if trade.order.account == intent.account and trade.order.orderRef in allowed]
        completed_rows = getattr(observed, "completed_orders", ())
        completed_orders = [ObservedSubmissionOrder(
                    order_id=str(row.order_id), order_reference=row.order_reference, status=row.status,
                    contract_id=row.contract_id, source="completed")
                for row in completed_rows if row.account == intent.account
                and row.order_reference in allowed]
        observed_fills = [ObservedSubmissionFill(execution_id=str(fill.execution.execId),
                           order_reference=fill.execution.orderRef, order_id=str(fill.execution.orderId),
                           quantity=self._normalize_optional_float(fill.execution.shares),
                           price=self._normalize_optional_float(fill.execution.price))
                          for fill in fills if fill.execution.acctNumber == intent.account
                          and fill.execution.orderRef in allowed]
        observation = SubmissionBrokerObservation(request_id=request_id, account=intent.account,
                                                   broker_reference=intent.broker_reference, orders=orders,
                                                   completed_orders=completed_orders,
                                                   completed_orders_observed_at_least=getattr(observed, "completed_orders_observed_at_least", 0),
                                                   completed_orders_truncated=getattr(observed, "completed_orders_truncated", False),
                                                   fills=observed_fills,
                                                   observed_at=datetime.now(UTC))
        if observation.completed_orders_truncated:
            observation.notice += " Completed-order history reached its observation bound; absence of a match is inconclusive."
        if not intent.broker_reference:
            observation.notice += " Replacements retain the original order reference and are not matched by this tool."
        return observation

    async def _submit_normalized_order(self, request: OrderPreviewRequest, binding: tuple[int, str], con_id: int,
                                       broker_reference: str, *, market_quote_times: tuple[datetime | None, datetime | None] | None = None,
                                       account_observed_at: datetime | None = None,
                                       fx_quote_times: tuple[tuple[int, datetime | None, datetime | None], ...] | None = None) -> OrderSubmissionResponse:
        async with self._request_lock:
            with PaperAcknowledgements(self._client, binding) as ack:
                if request.order_type == "BRACKET":
                    trades = await self._client.place_bracket_order(
                        instrument_type=request.instrument_type,
                        symbol=request.symbol,
                        action=request.action,
                        quantity=request.quantity,
                        exchange=request.exchange,
                        currency=request.currency,
                        primary_exchange=request.primary_exchange,
                        entry_limit_price=request.entry_limit_price or 0.0,
                        take_profit_price=request.take_profit_price or 0.0,
                        stop_loss_price=request.stop_price or 0.0,
                        time_in_force=request.time_in_force,
                        expected_binding=binding,
                        expected_con_id=con_id,
                        broker_reference=broker_reference,
                        account_observed_at=account_observed_at,
                        fx_quote_times=fx_quote_times,
                    )
                    if len(trades) != 3:
                        raise TradingValidationError("Unexpected order leg count; broker reconciliation is required")
                    parent = trades[0]
                    order_id = f"{parent.order.orderId}:{len(trades)}"
                    status = str(parent.orderStatus.status)
                    bracket_trades = trades
                else:
                    trade = await self._client.place_order(
                        instrument_type=request.instrument_type,
                        symbol=request.symbol,
                        action=request.action,
                        quantity=request.quantity,
                        exchange=request.exchange,
                        currency=request.currency,
                        primary_exchange=request.primary_exchange,
                        order_type=request.order_type,
                        limit_price=request.limit_price or request.entry_limit_price,
                        stop_price=request.stop_price,
                        time_in_force=request.time_in_force,
                        expected_binding=binding,
                        expected_con_id=con_id,
                        broker_reference=broker_reference,
                        market_quote_times=market_quote_times,
                        account_observed_at=account_observed_at,
                        fx_quote_times=fx_quote_times,
                    )
                    order_id = str(trade.order.orderId)
                    status = str(trade.orderStatus.status)
                    bracket_trades = None
                expected_trades = bracket_trades if bracket_trades is not None else [trade]
                if len(expected_trades) != (3 if request.order_type == "BRACKET" else 1):
                    raise TradingValidationError("Unexpected order leg count; broker reconciliation is required")
                await ack.wait(expected_trades, con_id, broker_reference, self._settings.ib_request_timeout_seconds)
                status = str(expected_trades[0].orderStatus.status)

        self._audit_logger.info("order_submitted")
        response = OrderSubmissionResponse(
            instrument_type=request.instrument_type,
            order_id=order_id,
            status=status,
            broker_account=binding[1],
            broker_client_id=(trade.order.clientId if bracket_trades is None else None),
            broker_perm_id=(trade.order.permId if bracket_trades is None and trade.order.permId > 0 else None),
            broker_contract_id=con_id,
            symbol=request.symbol,
            action=request.action,
            quantity=request.quantity,
            order_type=request.order_type,
            limit_price=request.limit_price or request.entry_limit_price,
            stop_price=request.stop_price,
            take_profit_price=request.take_profit_price,
            time_in_force=request.time_in_force,
            client_request_id=request.client_request_id,
            idempotent_replay=False,
        )
        if bracket_trades is not None:
            self._record_bracket_trade_lifecycle(
                trades=bracket_trades,
                source_event_type="bracket_order_child_submitted",
                client_request_id=request.client_request_id,
                account=binding[1],
            )
        return response

    def _policy_profile(self) -> PolicyProfile:
        resolved_mode: Literal["paper", "live"]
        if self._client.connected_mode in {"paper", "live"}:
            resolved_mode = self._client.connected_mode
        elif self._settings.ib_target_mode == "live":
            resolved_mode = "live"
        elif self._settings.ib_target_mode == "paper":
            resolved_mode = "paper"
        else:
            resolved_mode = self._settings.ib_preferred_mode

        live = resolved_mode == "live"
        if live:
            return PolicyProfile(
                name="live",
                max_trade_notional=self._settings.risk_live_trade_notional,
                max_position_notional=self._settings.risk_live_position_notional,
                max_symbol_concentration_pct=self._settings.risk_live_symbol_concentration_pct,
                max_daily_new_exposure=self._settings.risk_live_daily_new_exposure,
                max_open_orders_per_symbol=self._settings.risk_live_max_open_orders_per_symbol,
                block_delayed_market_orders=self._settings.risk_block_delayed_market_orders,
                max_market_spread_bps=self._settings.risk_max_market_spread_bps,
                require_limit_for_wide_spread=self._settings.risk_require_limit_for_wide_spread,
                wide_spread_bps=self._settings.risk_wide_spread_bps,
                require_approval_for_all=self._settings.risk_live_require_approval,
                approval_trade_notional=self._settings.risk_live_approval_trade_notional,
            )
        return PolicyProfile(
            name="paper",
            max_trade_notional=self._settings.risk_max_trade_notional,
            max_position_notional=self._settings.risk_max_position_notional,
            max_symbol_concentration_pct=self._settings.risk_max_symbol_concentration_pct,
            max_daily_new_exposure=self._settings.risk_max_daily_new_exposure,
            max_open_orders_per_symbol=self._settings.risk_max_open_orders_per_symbol,
            block_delayed_market_orders=self._settings.risk_block_delayed_market_orders,
            max_market_spread_bps=self._settings.risk_max_market_spread_bps,
            require_limit_for_wide_spread=self._settings.risk_require_limit_for_wide_spread,
            wide_spread_bps=self._settings.risk_wide_spread_bps,
            require_approval_for_all=False,
            approval_trade_notional=self._settings.risk_paper_approval_trade_notional,
        )

    def _execution_mode(self) -> Literal["paper", "live"]:
        if self._client.connected_mode in {"paper", "live"}:
            return self._client.connected_mode
        if self._settings.ib_target_mode == "live":
            return "live"
        if self._settings.ib_target_mode == "paper":
            return "paper"
        return self._settings.ib_preferred_mode

    def _assert_live_order_submission_allowed(self) -> None:
        if self._execution_mode() == "live":
            raise TradingValidationError(
                "Live order submission is blocked until verified cumulative daily exposure is enforced."
            )

    def _approval_mandate_response(self, mandate: ApprovalMandate) -> ApprovalMandateResponse:
        from app.services.oca_approval_scope import validated_scope
        kind = mandate.request_context.get("scope_kind", "single_order")
        scope = validated_scope(mandate.request_context.get("oca_scope")) if kind == "oca_pair" else None
        return ApprovalMandateResponse(
            instrument_type=mandate.instrument_type,
            scope_kind=kind,
            oca_pair_scope=scope,
            mandate_id=mandate.mandate_id,
            status=mandate.status,
            created_at=mandate.created_at.isoformat(),
            expires_at=mandate.expires_at.isoformat(),
            target_mode=mandate.target_mode,
            symbols=mandate.symbols,
            contract_ids=self._mandate_contract_ids(mandate),
            actions=mandate.actions,
            max_order_notional=mandate.max_order_notional,
            account=_string_or_none(mandate.request_context.get("risk_account")),
            base_currency=_string_or_none(mandate.request_context.get("risk_currency")),
            max_uses=mandate.max_uses,
            uses_consumed=mandate.uses_consumed,
            note=mandate.note,
            requester=mandate.requester,
            approved_by=mandate.approved_by,
        )

    def _approval_mandate_record(self, mandate_id: str) -> ApprovalMandate:
        row = ApprovalMandateStore.get_or_none(ApprovalMandateStore.mandate_id == mandate_id)
        if row is None:
            raise TradingValidationError(f"Unknown mandate_id={mandate_id}")
        try:
            mandate = self._mandate_from_row(row)
        except Exception as exc:
            raise TradingValidationError("Approval mandate data is invalid") from exc
        if mandate.status not in {"consumed", "expired", "rejected", "revoked"} and mandate.expires_at <= datetime.now(UTC):
            mandate.status = "expired"
        if mandate.status == "approved" and mandate.uses_consumed >= mandate.max_uses:
            mandate.status = "consumed"
        return mandate

    @staticmethod
    def _mandate_from_row(row: ApprovalMandateStore) -> ApprovalMandate:
        symbols = json.loads(row.symbols_json)["symbols"]
        actions = json.loads(row.actions_json)["actions"]
        if not isinstance(symbols, list) or not isinstance(actions, list):
            raise ValueError("Invalid approval scope")
        request = OrderPreviewRequest(**json.loads(row.request_json)) if row.request_json else None
        guardrails = ExecutionGuardrailsResponse(**json.loads(row.guardrails_json)) if row.guardrails_json else None
        limit, maximum, used = float(row.max_order_notional), int(row.max_uses), int(row.uses_consumed)
        if (not math.isfinite(limit) or limit <= 0 or maximum <= 0 or used < 0 or used > maximum
                or row.expires_at.tzinfo is None or row.expires_at.utcoffset() is None):
            raise ValueError("Invalid approval limits")
        if any(not isinstance(value, str) for value in [*symbols, *actions]):
            raise ValueError("Invalid approval scope")
        context = _json_object(row.request_context_json)
        kind = context.get("scope_kind", "single_order")
        if kind not in {"single_order", "oca_pair"} or (row.policy_decision == "oca_pair_only") != (kind == "oca_pair"):
            raise ValueError("Invalid mandate kind")
        if kind == "oca_pair":
            from app.services.oca_approval_scope import validated_scope
            scope = validated_scope(context.get("oca_scope"))
            if (row.target_mode != "paper" or maximum != 1 or row.request_json or row.guardrails_json
                    or scope.instrument_type != InstrumentType(row.instrument_type)
                    or scope.account != context.get("risk_account") or scope.base_currency != context.get("risk_currency")
                    or context.get("contract_ids") != [scope.con_id] or symbols != [scope.symbol.upper()]
                    or actions != ["SELL"] or limit != scope.estimated_combined_notional_base
                    or (scope.scope_version == 2 and (row.requester != scope.requester
                        or any(getattr(scope, key) != context.get(key)
                            for key in ("requester", "request_source", "agent_id", "run_id", "strategy_id"))))):
                raise ValueError("Inconsistent OCA approval scope")
        return ApprovalMandate(
            mandate_id=row.mandate_id, status=row.status, created_at=row.created_at, expires_at=row.expires_at,
            instrument_type=InstrumentType(row.instrument_type), target_mode=row.target_mode,
            symbols=[value.upper() for value in symbols], actions=[value.upper() for value in actions],
            max_order_notional=limit, max_uses=maximum, uses_consumed=used, note=row.note,
            requester=row.requester, approved_by=row.approved_by, request=request,
            policy_decision=row.policy_decision, approval_required=bool(row.approval_required) if row.approval_required is not None else None,
            guardrails=guardrails, request_context=context,
        )

    @staticmethod
    def _assert_mandate_pending(mandate: ApprovalMandate) -> None:
        if mandate.status != "pending":
            raise TradingValidationError(f"Approval mandate is not pending: status={mandate.status}")
        if mandate.expires_at <= datetime.now(UTC):
            mandate.status = "expired"
            raise TradingValidationError("Approval mandate has expired")

    def _approval_queue_count(self) -> int:
        now = datetime.now(UTC)
        count = 0
        for row in ApprovalMandateStore.select().where(ApprovalMandateStore.status == "pending"):
            try:
                if self._mandate_from_row(row).expires_at > now:
                    count += 1
            except Exception:
                continue
        return count

    @staticmethod
    def _persist_approval_mandate(mandate: ApprovalMandate) -> None:
        request_payload = _model_payload(mandate.request) if mandate.request is not None else None
        guardrails_payload = _model_payload(mandate.guardrails) if mandate.guardrails is not None else None
        ApprovalMandateStore.insert(
            mandate_id=mandate.mandate_id,
            status=mandate.status,
            created_at=mandate.created_at,
            expires_at=mandate.expires_at,
            instrument_type=str(mandate.instrument_type),
            target_mode=mandate.target_mode,
            symbols_json=dump_json({"symbols": mandate.symbols}),
            actions_json=dump_json({"actions": mandate.actions}),
            max_order_notional=str(mandate.max_order_notional),
            max_uses=str(mandate.max_uses),
            uses_consumed=str(mandate.uses_consumed),
            note=mandate.note,
            requester=mandate.requester,
            approved_by=mandate.approved_by,
            request_json=dump_json(request_payload) if request_payload is not None else None,
            policy_decision=mandate.policy_decision,
            approval_required=mandate.approval_required,
            guardrails_json=dump_json(guardrails_payload) if guardrails_payload is not None else None,
            request_context_json=dump_json(mandate.request_context),
        ).on_conflict(
            conflict_target=[ApprovalMandateStore.mandate_id],
            update={
                ApprovalMandateStore.status: mandate.status,
                ApprovalMandateStore.expires_at: mandate.expires_at,
                ApprovalMandateStore.symbols_json: dump_json({"symbols": mandate.symbols}),
                ApprovalMandateStore.actions_json: dump_json({"actions": mandate.actions}),
                ApprovalMandateStore.max_order_notional: str(mandate.max_order_notional),
                ApprovalMandateStore.max_uses: str(mandate.max_uses),
                ApprovalMandateStore.uses_consumed: str(mandate.uses_consumed),
                ApprovalMandateStore.note: mandate.note,
                ApprovalMandateStore.requester: mandate.requester,
                ApprovalMandateStore.approved_by: mandate.approved_by,
                ApprovalMandateStore.request_json: dump_json(request_payload) if request_payload is not None else None,
                ApprovalMandateStore.policy_decision: mandate.policy_decision,
                ApprovalMandateStore.approval_required: mandate.approval_required,
                ApprovalMandateStore.guardrails_json: dump_json(guardrails_payload) if guardrails_payload is not None else None,
                ApprovalMandateStore.request_context_json: dump_json(mandate.request_context),
            },
        ).execute()

    def _insert_audit_event(self, event_type: str, payload: dict[str, object]) -> None:
        """Synchronously insert into the caller's transaction, if one exists."""
        audit_fields = self._extract_audit_fields(event_type, payload)
        AuditEventRecord.insert(
            event_id=str(uuid4()),
            event_type=event_type,
            created_at=datetime.now(UTC),
            actor=audit_fields["actor"],
            requester=audit_fields["requester"],
            request_source=audit_fields["request_source"],
            agent_id=audit_fields["agent_id"],
            run_id=audit_fields["run_id"],
            strategy_id=audit_fields["strategy_id"],
            symbol=audit_fields["symbol"],
            order_id=audit_fields["order_id"],
            client_request_id=audit_fields["client_request_id"],
            approval_id=audit_fields["approval_id"],
            status=audit_fields["status"],
            policy_decision=audit_fields["policy_decision"],
            payload_json=dump_json(payload),
        ).execute()

    async def _write_audit_event(self, event_type: str, payload: dict[str, object]) -> None:
        async with self._runtime.audit_lock:
            self._insert_audit_event(event_type, payload)

    async def _consume_matching_approval_mandate(
        self,
        request: OrderPreviewRequest,
        guardrails: ExecutionGuardrailsResponse,
        *, journal_operation: str | None = None, journal_request: BaseModel | None = None,
        account: str | None = None,
    ) -> ApprovalMandate | None:
        connected_mode = self._client.connected_mode or self._settings.ib_target_mode
        estimated_notional = guardrails.estimated_notional_base
        if (estimated_notional is None or estimated_notional <= 0 or not math.isfinite(estimated_notional)
                or not guardrails.account or not guardrails.base_currency or not guardrails.con_id):
            return None

        async with self._runtime.approval_lock:
            mandate = None
            with database.atomic("IMMEDIATE"):
                for row in ApprovalMandateStore.select().where(ApprovalMandateStore.status == "approved"):
                    try:
                        candidate = self._mandate_from_row(row)
                    except Exception:
                        continue
                    if not self._mandate_matches_request(candidate, request, connected_mode, estimated_notional,
                                                         guardrails.account, guardrails.base_currency, guardrails.con_id):
                        continue
                    candidate.uses_consumed += 1
                    if candidate.uses_consumed >= candidate.max_uses:
                        candidate.status = "consumed"
                    if journal_operation is not None:
                        if journal_request is None or not account or account != guardrails.account:
                            raise TradingValidationError("Verified journal account and request are required")
                        if submission_journal.begin(journal_operation, journal_request, account=account) is not None:
                            raise TradingValidationError("Submission changed during approval consumption")
                    self._persist_approval_mandate(candidate)
                    self._insert_audit_event("approval_mandate_consumed", {
                        **candidate.request_context,
                        **self._audit_context_from_request(request),
                        "mandate_id": candidate.mandate_id,
                        "symbol": request.symbol,
                        "client_request_id": request.client_request_id,
                        "policy_decision": guardrails.policy_decision,
                        "status": candidate.status,
                    })
                    mandate = candidate
                    break
            if mandate is not None:
                self._runtime.approval_mandates[mandate.mandate_id] = mandate
                return mandate
        return None

    @staticmethod
    def _mandate_contract_ids(mandate: ApprovalMandate) -> list[int]:
        values = mandate.request_context.get("contract_ids")
        if (not isinstance(values, list) or not values or len(values) > 100
                or any(type(value) is not int or value <= 0 for value in values)
                or len(values) != len(set(values))):
            return []
        return values.copy()

    def _mandate_matches_request(
        self,
        mandate: ApprovalMandate,
        request: OrderPreviewRequest,
        connected_mode: str | None,
        estimated_notional: float,
        account: str,
        base_currency: str,
        con_id: int,
    ) -> bool:
        now = datetime.now(UTC)
        if mandate.policy_decision == "oca_pair_only" or mandate.request_context.get("scope_kind", "single_order") != "single_order":
            return False
        if mandate.status != "approved":
            return False
        if mandate.expires_at <= now:
            return False
        if mandate.uses_consumed >= mandate.max_uses:
            return False
        if mandate.instrument_type != request.instrument_type:
            return False
        if (mandate.request_context.get("risk_account") != account
                or mandate.request_context.get("risk_currency") != base_currency):
            return False
        if con_id not in self._mandate_contract_ids(mandate):
            return False
        if mandate.target_mode != "auto" and connected_mode is not None and mandate.target_mode != connected_mode:
            return False
        if mandate.symbols and request.symbol.upper() not in mandate.symbols:
            return False
        if mandate.actions and request.action.upper() not in mandate.actions:
            return False
        if estimated_notional > mandate.max_order_notional:
            return False
        return True

    @staticmethod
    def _extract_audit_fields(event_type: str, payload: dict[str, object]) -> dict[str, str | None]:
        response = payload.get("response")
        response_dict = response if isinstance(response, dict) else {}

        actor = _string_or_none(payload.get("actor"))
        requester = _string_or_none(payload.get("requester"))
        request_source = _string_or_none(payload.get("request_source"))
        agent_id = _string_or_none(payload.get("agent_id"))
        run_id = _string_or_none(payload.get("run_id"))
        strategy_id = _string_or_none(payload.get("strategy_id"))
        symbol = _string_or_none(payload.get("symbol")) or _string_or_none(response_dict.get("symbol"))
        order_id = _string_or_none(payload.get("order_id")) or _string_or_none(response_dict.get("order_id"))
        client_request_id = _string_or_none(payload.get("client_request_id")) or _string_or_none(
            response_dict.get("client_request_id")
        )
        approval_id = _string_or_none(payload.get("approval_id")) or _string_or_none(payload.get("mandate_id"))
        status = _string_or_none(payload.get("status")) or _string_or_none(response_dict.get("status"))
        policy_decision = _string_or_none(payload.get("policy_decision"))

        if event_type.startswith("approval_") and actor is None:
            actor = _string_or_none(payload.get("requester"))

        return {
            "actor": actor,
            "requester": requester,
            "request_source": request_source,
            "agent_id": agent_id,
            "run_id": run_id,
            "strategy_id": strategy_id,
            "symbol": symbol,
            "order_id": order_id,
            "client_request_id": client_request_id,
            "approval_id": approval_id,
            "status": status,
            "policy_decision": policy_decision,
        }

    @staticmethod
    def _audit_context_from_request(request: OrderPreviewRequest) -> dict[str, object]:
        return {
            "requester": request.requester,
            "request_source": request.request_source,
            "agent_id": request.agent_id,
            "run_id": request.run_id,
            "strategy_id": request.strategy_id,
        }

    def _record_order_lifecycle_from_submission(self, response: OrderSubmissionResponse, source_event_type: str) -> None:
        self._record_order_lifecycle(
            order_id=response.order_id,
            source_event_type=source_event_type,
            symbol=response.symbol,
            action=response.action,
            order_type=response.order_type,
            quantity=response.quantity,
            limit_price=response.limit_price,
            stop_price=response.stop_price,
            time_in_force=response.time_in_force,
            latest_status=response.status,
            client_request_id=response.client_request_id,
            payload=_model_payload(response),
        )

    def _record_bracket_trade_lifecycle(
        self,
        *,
        trades: list[Trade],
        source_event_type: str,
        client_request_id: str | None,
        account: str,
    ) -> None:
        for index, trade in enumerate(trades):
            role = ("parent", "take_profit", "stop_loss")[index] if index < 3 else f"leg_{index}"
            open_order = self._open_order_response(trade)
            self._record_order_lifecycle(
                order_id=open_order.order_id,
                source_event_type=source_event_type,
                symbol=open_order.symbol,
                action=open_order.action,
                order_type=open_order.order_type,
                quantity=open_order.total_quantity,
                limit_price=open_order.limit_price,
                stop_price=open_order.stop_price,
                time_in_force=open_order.time_in_force,
                latest_status=open_order.status,
                client_request_id=client_request_id,
                payload={**open_order.model_dump(), "bracket_role": role, "broker_account": account,
                         "broker_client_id": open_order.client_id, "broker_perm_id": trade.order.permId or None,
                         "broker_contract_id": open_order.con_id},
            )

    @staticmethod
    def _record_order_lifecycle(
        *,
        order_id: str,
        source_event_type: str,
        payload: dict[str, object],
        symbol: str | None = None,
        action: str | None = None,
        order_type: str | None = None,
        quantity: float | None = None,
        limit_price: float | None = None,
        stop_price: float | None = None,
        time_in_force: str | None = None,
        latest_status: str | None = None,
        client_request_id: str | None = None,
    ) -> None:
        OrderLifecycleRecord.insert(
            event_id=str(uuid4()),
            order_id=order_id,
            symbol=symbol,
            action=action,
            order_type=order_type,
            quantity=str(quantity) if quantity is not None else None,
            limit_price=str(limit_price) if limit_price is not None else None,
            stop_price=str(stop_price) if stop_price is not None else None,
            time_in_force=time_in_force,
            latest_status=latest_status,
            client_request_id=client_request_id,
            source_event_type=source_event_type,
            updated_at=datetime.now(UTC),
            payload_json=dump_json(payload),
        ).execute()

    def _record_position_snapshot(self, position: PositionResponse, *, source: str) -> None:
        PositionSnapshotRecord.insert(
            snapshot_id=str(uuid4()),
            symbol=position.symbol,
            account=position.account,
            exchange=position.exchange,
            currency=position.currency,
            position=str(position.position),
            average_cost=str(position.average_cost),
            captured_at=datetime.now(UTC),
            source=source,
        ).execute()

    def _reconciliation_lifecycle_rows(self, *, legacy_events: Counter[str] | None = None) -> list[OrderLifecycleRecord]:
        # Order IDs can be reused across accounts and clients. Keep each
        # complete broker identity's latest event independently.
        query = OrderLifecycleRecord.select().order_by(
            OrderLifecycleRecord.updated_at.desc(), OrderLifecycleRecord.event_id.desc()
        )
        latest: dict[tuple, OrderLifecycleRecord] = {}
        # A partial history could hide active orders. Bound memory and reject
        # overflow before using any result for reconciliation.
        history_limit = 100_000
        for index, row in enumerate(query.iterator()):
            if index >= history_limit:
                raise TradingValidationError("Local reconciliation history exceeds the supported row limit")
            if legacy_events is not None and (row.source_event_type == "broker_reconcile_missing"
                                              or row.latest_status == "BrokerMissing"):
                legacy_events['broker_missing'] += 1
            # Legacy observations cannot supersede a broker-acknowledged lifecycle state.
            if row.source_event_type in {"broker_fill", "broker_reconcile_missing"} or row.latest_status == "BrokerMissing":
                continue
            try:
                payload = json.loads(row.payload_json)
                account = payload.get("broker_account")
                client = payload.get("broker_client_id")
                perm = payload.get("broker_perm_id")
                contract = payload.get("broker_contract_id")
            except (ValueError, TypeError, AttributeError):
                account = client = perm = contract = None
            key = scoped_order_identity(row.order_id, account, client, perm, contract)
            if key is None:
                # An unscoped order ID is not globally unique.
                key = ("unscoped_event", row.event_id)
            latest.setdefault(key, row)
        return list(latest.values())

    def _latest_order_lifecycle_rows(self) -> list[OrderLifecycleRecord]:
        query = cast(
            ModelSelect,
            OrderLifecycleRecord.select().order_by(OrderLifecycleRecord.updated_at.desc()),
        )
        latest_by_order_id: dict[str, OrderLifecycleRecord] = {}
        for row in cast(list[OrderLifecycleRecord], list(query)):
            order_id = cast(str | None, row.order_id)
            if order_id is None or order_id in latest_by_order_id:
                continue
            latest_by_order_id[order_id] = row
        return list(latest_by_order_id.values())

    def _load_persistent_state(self) -> None:
        self._runtime.idempotency_records.clear()
        self._runtime.approval_mandates.clear()

        for row in IdempotencyRecord.select():
            try:
                response = OrderSubmissionResponse(**json.loads(row.response_json))
                self._runtime.idempotency_records[row.client_request_id] = response
            except Exception:
                continue

        for row in ApprovalMandateStore.select():
            try:
                self._runtime.approval_mandates[row.mandate_id] = self._mandate_from_row(row)
            except Exception:
                continue

    def _remember_policy_block(self, response: ExecutionGuardrailsResponse) -> None:
        summary = f"{response.symbol}:{response.order_type}:{'; '.join(response.blockers[:2])}"
        self._runtime.recent_policy_blocks.appendleft(summary)
        self._audit_logger.warning("policy_block symbol=%s order_type=%s blockers=%s", response.symbol, response.order_type, response.blockers)

    @staticmethod
    def _open_order_response(trade: Trade) -> OpenOrderResponse:
        return OpenOrderResponse(
            instrument_type=TradingService._instrument_type_if_supported(trade.contract),
            sec_type=str(getattr(trade.contract, "secType", "") or ""),
            con_id=(getattr(trade.contract, "conId", None)
                    if type(getattr(trade.contract, "conId", None)) is int
                    and 0 < getattr(trade.contract, "conId", 0) < 2147483647 else None),
            local_symbol=str(getattr(trade.contract, "localSymbol", "") or ""),
            trading_class=str(getattr(trade.contract, "tradingClass", "") or ""),
            expiry=str(getattr(trade.contract, "lastTradeDateOrContractMonth", "") or ""),
            strike=TradingService._normalize_optional_float(getattr(trade.contract, "strike", None)),
            right=str(getattr(trade.contract, "right", "") or ""),
            multiplier=str(getattr(trade.contract, "multiplier", "") or ""),
            order_id=str(trade.order.orderId),
            perm_id=str(trade.order.permId),
            client_id=trade.order.clientId,
            symbol=trade.contract.symbol,
            exchange=trade.contract.exchange,
            currency=trade.contract.currency,
            action=trade.order.action,
            order_type=trade.order.orderType,
            total_quantity=float(trade.order.totalQuantity),
            limit_price=TradingService._normalize_optional_float(getattr(trade.order, "lmtPrice", None)),
            stop_price=TradingService._normalize_optional_float(getattr(trade.order, "auxPrice", None)),
            time_in_force=getattr(trade.order, "tif", None),
            status=trade.orderStatus.status,
        )

    @staticmethod
    def _instrument_type_from_contract(contract) -> InstrumentType:
        sec_type = str(getattr(contract, "secType", "")).upper()
        if sec_type in {"CASH", "FOREX"}:
            return InstrumentType.FOREX
        if sec_type == "STK":
            return InstrumentType.STOCK
        raise TradingValidationError(f"Unsupported broker security type {sec_type or '<missing>'}; cannot treat it as stock")

    @staticmethod
    def _instrument_type_if_supported(contract) -> InstrumentType | None:
        """Return a simplified instrument type only where the mapping is exact."""
        sec_type = str(getattr(contract, "secType", "")).upper()
        if sec_type in {"CASH", "FOREX"}:
            return InstrumentType.FOREX
        if sec_type == "STK":
            return InstrumentType.STOCK
        return None

    @staticmethod
    def _deserialize_instrument_type(value: object) -> InstrumentType:
        if value is None:
            return InstrumentType.STOCK
        return InstrumentType(str(value).strip().lower())

    @staticmethod
    def _normalize_broker_side(side: str | None) -> str | None:
        if side == "BOT":
            return "BUY"
        if side == "SLD":
            return "SELL"
        return side

    @staticmethod
    def _format_exception_detail(exc: Exception) -> str:
        return connection_failure_category(exc)

    @staticmethod
    def _normalize_optional_float(value: object) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            return float(value)
        if isinstance(value, (int, float, Decimal)):
            numeric = float(value)
            if not math.isfinite(numeric):
                return None
            # IB uses extreme sentinel values for unset numeric fields such as auxPrice.
            if abs(numeric) >= 1e100:
                return None
            return numeric
        return None

    @classmethod
    def _normalize_positive_price(cls, value: object) -> float | None:
        price = cls._normalize_optional_float(value)
        return price if price is not None and price > 0 else None

    @classmethod
    def _normalize_historical_bar(cls, bar: object) -> HistoricalBarResponse:
        raw_time = getattr(bar, "date", None) or getattr(bar, "time", None)
        if raw_time is None or not str(raw_time).strip():
            raise TradingValidationError("Broker historical bar lacks a timestamp")
        if isinstance(raw_time, datetime):
            time_value = raw_time.isoformat()
        else:
            time_value = str(raw_time)
        values = [getattr(bar, 'open', getattr(bar, 'open_', None)), getattr(bar, 'high', None),
                  getattr(bar, 'low', None), getattr(bar, 'close', None)]
        if any(isinstance(value, bool) or cls._normalize_optional_float(value) is None for value in values):
            raise TradingValidationError("Broker historical bar has invalid or missing OHLC values")
        opening, high, low, close = (float(value) for value in values)
        if high < max(opening, close, low) or low > min(opening, close, high):
            raise TradingValidationError("Broker historical bar has inconsistent OHLC values")
        volume = cls._normalize_optional_float(getattr(bar, "volume", None))
        count = getattr(bar, "barCount", getattr(bar, "count", None))
        return HistoricalBarResponse(
            time=time_value,
            open=opening, high=high, low=low, close=close,
            volume=volume if volume is not None and volume >= 0 else None,
            average=cls._normalize_optional_float(getattr(bar, "average", getattr(bar, "wap", None))),
            bar_count=count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None,
        )

    @staticmethod
    def _historical_bars_ordered(bars: list[HistoricalBarResponse]) -> bool:
        if not bars:
            return False
        try:
            timestamps = [datetime.fromisoformat(bar.time) for bar in bars]
            return all(a < b for a, b in zip(timestamps, timestamps[1:]))
        except (ValueError, TypeError):
            return False

    @staticmethod
    def _volume_weighted_average_price(bars: list[HistoricalBarResponse]) -> float | None:
        weighted_total = 0.0
        total_volume = 0.0
        for bar in bars:
            volume = bar.volume
            if volume is None or not math.isfinite(volume) or volume < 0:
                return None
            if volume == 0:
                continue
            if bar.average is None or not math.isfinite(bar.average):
                return None
            weighted_total += bar.average * volume
            total_volume += volume
        if total_volume <= 0 or not math.isfinite(weighted_total) or not math.isfinite(total_volume):
            return None
        result = weighted_total / total_volume
        return result if math.isfinite(result) else None

    @staticmethod
    def _mid_price(bid: float | None, ask: float | None) -> float | None:
        if bid is None or ask is None:
            return None
        return (bid + ask) / 2

    @staticmethod
    def _reference_price_for_order(*, snapshot: MarketSnapshotResponse, request: OrderPreviewRequest) -> float | None:
        # A low sell limit is a minimum execution price, not a safe valuation
        # of the position. Ignore IB's negative/unset values and use the highest
        # valid observed or order price as a conservative estimate, not a bound.
        candidates = (request.limit_price, request.entry_limit_price, request.stop_price,
                      snapshot.bid, snapshot.ask, snapshot.last, snapshot.mid_price, snapshot.close)
        valid = [float(value) for value in candidates if value is not None and math.isfinite(value) and value > 0]
        return max(valid) if valid else None

    @staticmethod
    def _quote_quality(*, data_mode: str, bid: float | None, ask: float | None, spread_bps: float | None, last: float | None) -> str:
        if data_mode == "unavailable":
            return "unavailable"
        if data_mode != "live":
            return "delayed"
        if bid is None or ask is None:
            return "partial"
        if spread_bps is not None and spread_bps < 0:
            return "crossed"
        if spread_bps is not None and spread_bps > 25:
            return "wide"
        if last is None:
            return "partial"
        return "good"

    @staticmethod
    def _preferred_account(summary: list[BrokerAccountValue]) -> str | None:
        accounts = {str(item.account) for item in summary if item.account and item.account != "All"}
        return next(iter(accounts)) if len(accounts) == 1 else None

    @classmethod
    def _pending_order_prices(cls, order: object) -> list[float]:
        # auxPrice is a trigger for STP orders but can instead be a trailing
        # offset for other order types. Do not interpret unknown types here.
        order_type = str(getattr(order, "orderType", "") or "").strip().upper()
        fields = {"LMT": ("lmtPrice",), "STP": ("auxPrice",),
                  "STP LMT": ("lmtPrice", "auxPrice")}.get(order_type)
        if fields is None:
            return []
        prices = [cls._normalize_positive_price(getattr(order, field, None)) for field in fields]
        return [price for price in prices if price is not None] if all(price is not None for price in prices) else []

    @classmethod
    def _estimate_other_pending_orders(cls, trades: list, portfolio: list, summary: list,
                                       account: str, base_currency: str | None,
                                       fx_rates: dict[str, float] | None = None) -> tuple[float, int]:
        total_base = 0.0
        unvalued = 0
        for trade in trades:
            contract, order = trade.contract, trade.order
            contract_id = getattr(contract, "conId", 0)
            currency = str(getattr(contract, "currency", "") or "").upper()
            sec_type = str(getattr(contract, "secType", "") or "").upper()
            multiplier = str(getattr(contract, "multiplier", "") or "")
            raw_total = getattr(order, "totalQuantity", None)
            raw_remaining = getattr(trade.orderStatus, "remaining", None)
            total = None if isinstance(raw_total, bool) else cls._normalize_optional_float(raw_total)
            remaining = None if isinstance(raw_remaining, bool) else cls._normalize_optional_float(raw_remaining)
            raw_cash_quantity = getattr(order, "cashQty", 0)
            cash_quantity_is_unset = (raw_cash_quantity is None or
                                      isinstance(raw_cash_quantity, (int, float))
                                      and not isinstance(raw_cash_quantity, bool)
                                      and math.isfinite(raw_cash_quantity) and abs(raw_cash_quantity) >= 1e100)
            cash_quantity = (0.0 if cash_quantity_is_unset else
                             None if isinstance(raw_cash_quantity, bool) else
                             cls._normalize_optional_float(raw_cash_quantity))
            symbol_currency = str(getattr(contract, "symbol", "") or "").upper()
            cash_pair_valid = (len(symbol_currency) == 3 and symbol_currency.isascii() and symbol_currency.isalpha()
                               and len(currency) == 3 and currency.isascii() and currency.isalpha()
                               and symbol_currency != currency)
            if (not base_currency or cls._preferred_account(summary) != account or not contract_id
                    or sec_type not in {"STK", "CASH"} or multiplier not in {"", "1"}
                    or not currency or getattr(order, "action", "") not in {"BUY", "SELL"}):
                unvalued += 1
                continue
            cash_order = sec_type == "CASH"
            if cash_order:
                # IBKR CASH totalQuantity is in the pair's first currency;
                # cashQty is a full notional in the second currency. Do not
                # prorate cashQty by OrderStatus.remaining, whose unit may not
                # be the cashQty denomination.
                if (not cash_pair_valid or cash_quantity is None or cash_quantity < 0
                        or (cash_quantity > 0 and total not in {None, 0.0})
                        or (cash_quantity == 0 and (total is None or total <= 0))
                        or (remaining is not None and (remaining < 0 or (total is not None and remaining > total)))):
                    unvalued += 1
                    continue
            elif total is None or total <= 0 or (remaining is not None and (remaining < 0 or remaining > total)):
                unvalued += 1
                continue
            matches = [item for item in portfolio if item.account == account and item.contract.conId == contract_id]
            if len(matches) > 1:
                unvalued += 1
                continue
            candidates = cls._pending_order_prices(order)
            needs_price = (not cash_order or
                           (cash_quantity == 0 and symbol_currency != base_currency))
            if not candidates and needs_price:
                unvalued += 1
                continue
            if matches:
                candidates.append(cls._normalize_positive_price(getattr(matches[0], "marketPrice", None)))
            prices = [price for price in candidates if price is not None]
            # Cross-currency rates must come from live, account-bound Paper
            # quote observations. Cached account summary rates are not evidence.
            if cash_order and cash_quantity and cash_quantity > 0:
                # cashQty is already denominated in the pair's second currency.
                rate = 1.0 if currency == base_currency else (fx_rates or {}).get(currency)
                amount = cash_quantity * rate if rate is not None and rate > 0 else math.nan
            elif cash_order:
                # totalQuantity is denominated in the pair's first currency.
                quantity = remaining if remaining is not None and remaining > 0 else total
                if symbol_currency == base_currency:
                    amount = quantity
                elif currency == base_currency and prices:
                    amount = quantity * max(prices)
                else:
                    rate = (fx_rates or {}).get(currency)
                    amount = quantity * max(prices) * rate if prices and rate is not None and rate > 0 else math.nan
            else:
                rate = (1.0 if currency == base_currency else (fx_rates or {}).get(currency))
                quantity = remaining if remaining is not None and remaining > 0 else total
                amount = quantity * max(prices) * rate if prices and rate is not None and rate > 0 else math.nan
            if not math.isfinite(amount) or not math.isfinite(total_base + amount):
                unvalued += 1
                continue
            total_base += amount
        return total_base, unvalued

    @staticmethod
    def _account_base_currency(summary: list[BrokerAccountValue], account: str | None) -> str | None:
        if not account:
            return None
        explicit_rows = [item for item in summary
                         if item.account == account and item.tag == "RealCurrency" and item.currency == "BASE"]
        if explicit_rows:
            values = [str(item.value).strip().upper() for item in explicit_rows if item.value]
            explicit = set(values)
            if len(values) != len(explicit_rows):
                return None
            if explicit == {"BASE"}:
                # Some IB account-value feeds report the currency sentinel in
                # the RealCurrency value too. In that case, fall through to
                # the unique non-BASE NetLiquidation currency below.
                pass
            else:
                if len(explicit) != 1 or "BASE" in explicit:
                    return None
                currency = next(iter(explicit))
                return currency if len(currency) == 3 and currency.isascii() and currency.isalpha() else None
        candidates = {str(item.currency).strip().upper() for item in summary
                      if item.account == account and item.tag == "NetLiquidation"
                      and item.currency and str(item.currency).strip().upper() != "BASE"}
        if len(candidates) != 1:
            return None
        currency = next(iter(candidates))
        return currency if len(currency) == 3 and currency.isascii() and currency.isalpha() else None

    @classmethod
    def _base_currency_amount(cls, summary: list[BrokerAccountValue], tag: str,
                              account: str | None, currency: str | None) -> float | None:
        if not account or not currency:
            return None
        value = cls._summary_float(summary, tag, account=account, currency=currency)
        # GrossPositionValue is a magnitude. A negative value is not a credit
        # against pending exposure and cannot be used to authorize an order.
        if tag == "GrossPositionValue" and value is not None and value < 0:
            return None
        return value

    @classmethod
    def _exchange_rate_to_base(cls, summary: list[BrokerAccountValue], account: str | None,
                               currency: str) -> float | None:
        if not account or cls._preferred_account(summary) != account:
            return None
        has_scoped = any(item.account == account and item.tag == "ExchangeRate" and item.currency == currency
                         for item in summary)
        scope = account if has_scoped else "All"
        return cls._summary_float(summary, "ExchangeRate", account=scope, currency=currency)

    @staticmethod
    def _summary_value(
        summary: list[BrokerAccountValue],
        tag: str,
        *,
        account: str | None = None,
        currency: str | None = None,
    ) -> str | None:
        if account is None:
            return None
        matches = set()
        for item in summary:
            if item.tag != tag:
                continue
            if account is not None and item.account != account:
                continue
            if currency is not None and item.currency != currency:
                continue
            value = item.value
            if value is not None:
                matches.add(str(value))
        return next(iter(matches)) if len(matches) == 1 else None

    @classmethod
    def _summary_float(
        cls,
        summary: list[BrokerAccountValue],
        tag: str,
        *,
        account: str | None = None,
        currency: str | None = None,
    ) -> float | None:
        value = cls._summary_value(summary, tag, account=account, currency=currency)
        if value is None:
            return None
        try:
            numeric = float(value)
        except ValueError:
            return None
        return numeric if math.isfinite(numeric) else None

    @staticmethod
    def _deserialize_optional_float(value: str | None) -> float | None:
        if value in (None, ""):
            return None
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None
        return numeric if math.isfinite(numeric) else None


def _string_or_none(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


@asynccontextmanager
async def trading_service_lifespan(settings: Settings) -> AsyncIterator[TradingService]:
    service = TradingService(settings)
    await service.startup()
    try:
        yield service
    finally:
        await service.shutdown()
