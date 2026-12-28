import asyncio
from contextlib import asynccontextmanager
import ipaddress
import logging
from typing import Annotated, Literal

from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field, StrictInt
from starlette.types import ASGIApp, Receive, Scope, Send

from app.services.products.capabilities import contract_capabilities
from app.core.config import get_settings
from app.core.errors import TradingAPIError, TradingValidationError
from app.core.instrument_types import InstrumentType
from app.core.logging import configure_logging
from app.core.security import (
    DIAGNOSTICS_SCOPE,
    EXECUTE_SCOPE,
    PREVIEW_SCOPE,
    READ_SCOPE,
    build_token_verifier,
    require_mcp_scopes,
)
from app.models.health import ReadinessResponse
from app.models.trading import (
    AccountSummaryResponse,
    AccountRiskSnapshotResponse,
    AccountPnLResponse,
    ApprovalDecisionRequest,
    ApprovalMandateRequest,
    ApprovalMandateResponse,
    AuditBehaviorSummaryResponse,
    AuditEventResponse,
    CashSizingRequest,
    CashSizingResponse,
    CancelAllOrdersResponse,
    CancelPnLSubscriptionRequest,
    CancelPnLSubscriptionResponse,
    ClosePositionRequest,
    ConnectivityProbeResponse,
    ContractDiscoveryRequest,
    ContractDiscoveryResponse,
    ContractVenueMarketRuleRequest,
    ContractVenueMarketRuleResponse,
    StockSymbolSearchRequest,
    StockSymbolSearchResponse,
    ContractCapabilitiesResponse,
    PaperMarginPreviewRequest,
    PaperMarginPreviewResponse,
    GenericPortfolioResponse,
    GenericOpenOrdersResponse,
    MarketRuleResponse,


    ComboQuoteRequest,
    ComboQuoteResponse,
    ComboHistoryRequest,
    ComboHistoryResponse,
    ComboLegHistoryResponse,
    GenericContractQuoteRequest,
    GenericContractQuoteResponse,
    MarketDepthVenuesResponse,
    GenericContractPnLRequest,
    GenericContractPnLResponse,
    GenericHistoryRequest,
    GenericHistoryResponse,

    OptionChainRequest,
    OptionChainsResponse,
    ExecutionReportResponse,
    BrokerExecutionSnapshot,
    BrokerLedgerComparisonResponse,
    DailyExposureReadResponse,
    ExecutionQualityResponse,
    ExecutionGuardrailsResponse,
    HistoricalBarsResponse,
    HistoricalNewsRequest,
    HistoricalNewsResponse,
    InstrumentContractSpec,
    LevelMapResponse,
    MarketSnapshotResponse,
    MarketSessionStatusResponse,
    MarketQuoteResponse,
    MultiTimeframeBarsResponse,
    NewsArticleResponse,
    NewsProvidersResponse,
    OpenOrderResponse,
    OpenPositionRequest,
    OrderAdvisorResponse,
    OrderCancellationResponse,
    LegacyFillAuditResponse,
    LegacyMissingAuditResponse,
    OrderLifecycleEventResponse,
    OrderStatusResponse,
    OrderPreviewRequest,
    OrderPreviewResponse,
    OrderReplaceRequest,
    ReplacementObservation,
    OrderSubmissionResponse,
    PolicyProfileResponse,
    PortfolioRiskSnapshotResponse,
    PnLSubscriptionsResponse,
    PositionExitOcaRequest,
    OcaPairApprovalRequest,
    OcaPairRiskPreviewResponse,
    PositionActionPlanResponse,
    PositionSnapshotResponse,
    PositionResponse,
    SymbolPnLResponse,
    QualifiedContractResponse,
    QualifiedStockContractResponse,
    ReducePositionRequest,
    BrokerReconciliationResponse,
    UnresolvedSubmissionIntentsResponse,
    ExecutionGuardStatus,
    PreEffectGuardRecoveryRequest,
    SubmissionBrokerObservation,
    SupportedInstrumentTypesResponse,
    SymbolConflictResponse,
    SymbolExposureResponse,
    TradeCandidateEvaluationResponse,
)
from app.services.trading import TradingService
from app.services import execution_guard, submission_journal

settings = get_settings()


def _mcp_security_signature(config):
    return (config.auth_enabled, config.auth_agent_token, config.auth_execute_token,
            config.mcp_http_issuer_url, config.mcp_http_resource_server_url,
            config.mcp_http_localhost_auth_bypass, config.mcp_http_localhost_bypass_scope,
            config.mcp_stdio_auth_bypass, config.mcp_http_host, config.mcp_http_port,
            config.enable_paper_margin_preview, config.ib_target_mode, config.ib_paper_account, config.ib_read_only,
            config.allow_paper_orders, config.allow_live_orders)


# FastMCP and its verifier are constructed once at import. Reject later
# configuration divergence instead of silently serving with mismatched auth.
_MCP_INITIAL_SECURITY = _mcp_security_signature(settings)
_active_trading_service: TradingService | None = None
_active_trading_service_lock = asyncio.Lock()
logger = logging.getLogger("uvicorn.app.mcp")


async def _with_market_data_timeout(coro, *, seconds: float | None = None):
    try:
        return await asyncio.wait_for(coro, timeout=seconds or (settings.ib_market_data_timeout_seconds + 1.0))
    except asyncio.TimeoutError as exc:
        raise TradingAPIError("Timed out waiting for market data from IB Gateway", code="market_data_timeout") from exc

auth_settings = (
    AuthSettings(
        issuer_url=settings.mcp_http_issuer_url,
        resource_server_url=settings.mcp_http_resource_server_url,
        validate_token_resource=True,
        required_scopes=[READ_SCOPE],
    )
    if settings.auth_enabled
    else None
)

mcp = FastMCP(
    "etrader-trading",
    host=settings.mcp_http_host,
    port=settings.mcp_http_port,
    streamable_http_path="/",
    auth=auth_settings,
    token_verifier=build_token_verifier(settings) if settings.auth_enabled else None,
)


@mcp.tool(name="trading_paper_margin_preview", title="Paper Margin Preview",
          description="Opt-in Paper-only broker what-if; not an order or risk approval.",
          annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
          structured_output=True, meta={"category": "risk", "risk_tier": "preview", "side_effects": "broker what-if request"})
async def paper_margin_preview(query: PaperMarginPreviewRequest) -> PaperMarginPreviewResponse:
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.paper_margin_preview(query)


@mcp.tool(name='trading_execution_guard_status', title='Execution guard status',
          description='Inspect execution guard state without exposing its secret token.',
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False), structured_output=True)
async def execution_guard_status() -> ExecutionGuardStatus:
    require_mcp_scopes(DIAGNOSTICS_SCOPE)
    async with current_trading_service():
        return ExecutionGuardStatus(**execution_guard.status())


@mcp.tool(name='trading_recover_pre_effect_guard', title='Recover pre-effect guard',
          description='Recover only a stopped guard proven to precede broker side effects and with no unresolved intents.',
          annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True), structured_output=True)
async def recover_pre_effect_guard(request: PreEffectGuardRecoveryRequest) -> ExecutionGuardStatus:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service():
        execution_guard.recover_pre_effect(request.guard_id, request.actor)
        return ExecutionGuardStatus(**execution_guard.status())


@mcp.tool(
    name="trading_discover_contracts",
    title="Discover broker contracts",
    description="Search IB contract details by security type and identifying fields. Read-only discovery does not imply market-data or trading support.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True),
    structured_output=True,
)
async def discover_contracts(query: ContractDiscoveryRequest) -> ContractDiscoveryResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.discover_contracts(query)


@mcp.tool(name="trading_market_rule", title="Read broker market rule increments",
          description="Read price increments for a broker market rule ID; use the ID for the intended exchange.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True), structured_output=True)
async def market_rule(market_rule_id: StrictInt) -> MarketRuleResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_market_rule(market_rule_id)


@mcp.tool(name="trading_contract_venue_market_rule", title="Resolve a contract venue market rule",
          description="Read venue-aligned price bands for a uniquely resolved contract; never validates or authorizes an order.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True), structured_output=True)
async def resolve_contract_venue_market_rule(query: ContractVenueMarketRuleRequest) -> ContractVenueMarketRuleResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.resolve_contract_venue_market_rule(query)


@mcp.tool(
    name="trading_market_depth_venues",
    title="Discover market-depth venues",
    description="List IBKR market-depth venues; this does not establish data entitlement, execution support or complete order books.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True),
    structured_output=True,
)
async def market_depth_venues(limit: int = 100) -> MarketDepthVenuesResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_market_depth_venues(limit)


@mcp.tool(
    name="trading_generic_contract_quote",
    title="Quote a broker contract",
    description=("Request market data for one qualified broker contract ID; excludes combo and continuous-future IDs. "
                 "`quote_available` may reflect a close only; inspect `has_two_sided_market` for both bid and ask. "
                 "No freshness or execution permission is implied."),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True),
    structured_output=True,
)
async def generic_contract_quote(query: GenericContractQuoteRequest) -> GenericContractQuoteResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_generic_contract_quote(query),
            seconds=service.quote_total_timeout_seconds,
        )


@mcp.tool(
    name="trading_combo_contract_quote",
    title="Quote a combination contract",
    description=("Request a broker quote for explicitly specified combo legs. Optional preview_action and "
                 "preview_quantity return deterministic full-fill and isolated single-leg quantity scenarios. "
                 "Routing guarantee, product pricing, margin and execution are not verified."),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True),
    structured_output=True,
)
async def combo_contract_quote(query: ComboQuoteRequest) -> ComboQuoteResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_combo_quote(query),
            seconds=service.combo_quote_total_timeout_seconds(len(query.legs)),
        )


@mcp.tool(
    name="trading_generic_contract_history",
    title="Historical bars for a broker contract",
    description="Read historical bars for one uniquely resolved IBKR contract. Combination contracts are not supported by this path.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True),
    structured_output=True,
)
async def generic_contract_history(query: GenericHistoryRequest) -> GenericHistoryResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_generic_history(query),
            seconds=service.historical_request_timeout_seconds,
        )


@mcp.tool(
    name="trading_combo_leg_history",
    title="Read combination leg histories",
    description="Read independent historical bars for explicit combo legs; results are not a synthesized combo price or execution quote.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True),
    structured_output=True,
)
async def combo_leg_history(query: ComboHistoryRequest) -> ComboLegHistoryResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_combo_leg_history(query),
            seconds=service.historical_total_timeout_seconds(len(query.legs)),
        )


@mcp.tool(
    name="trading_discover_option_chains",
    title="Discover option chains",
    description="Read option-chain expirations, strikes, multipliers and trading classes for a uniquely identified underlying. Individual combinations must still be qualified.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True),
    structured_output=True,
)
async def option_chains(query: OptionChainRequest) -> OptionChainsResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_option_chains(query)


@mcp.tool(name="trading_generic_portfolio", title="Observe broker portfolio contracts",
          description="Read account-scoped cached portfolio contracts; completeness and freshness are not established.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True), structured_output=True)
async def generic_portfolio(account: str | None = None) -> GenericPortfolioResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_generic_portfolio(account)


@mcp.tool(name="trading_generic_open_orders", title="Observe broker open orders",
          description="Read account-scoped open orders visible in this broker session; visibility may be incomplete.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True), structured_output=True)
async def generic_open_orders(account: str | None = None) -> GenericOpenOrdersResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_generic_open_orders(account)


@mcp.tool(name="trading_contract_capabilities", title="Read contract capability matrix",
          description="Report implemented software paths and their limitations; this does not establish broker entitlements.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False), structured_output=True)
async def generic_contract_capabilities(
    sec_type: Annotated[str | None, Field(min_length=1, max_length=24, pattern=r"^[A-Za-z+]+$")] = None,
) -> ContractCapabilitiesResponse:
    require_mcp_scopes(READ_SCOPE)
    return contract_capabilities(sec_type)


@mcp.tool(name="trading_combo_contract_history", title="Read combination history",
          description="Read broker-derived history for explicit combination legs; not execution approval.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True), structured_output=True)
async def combo_contract_history(query: ComboHistoryRequest) -> ComboHistoryResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_combo_history(query),
            seconds=service.historical_total_timeout_seconds(len(query.legs) + 1),
        )


def _verify_mcp_security_settings(config) -> None:
    if (_mcp_security_signature(config) != _MCP_INITIAL_SECURITY
            or _mcp_security_signature(get_settings()) != _MCP_INITIAL_SECURITY):
        raise ValueError("Application and initialized MCP security settings differ; restart with one configuration")


@mcp.tool(name="trading_search_stock_symbols", title="Search stock symbols",
          description="Search broker symbols and names; results require contract qualification.",
          annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True), structured_output=True)
async def search_stock_symbols(query: StockSymbolSearchRequest) -> StockSymbolSearchResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.search_stock_symbols(query)


def build_mcp_server(*, secure_http: bool) -> FastMCP:
    _verify_mcp_security_settings(get_settings())
    return mcp


class LocalhostMCPAuthBypassApp:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self.state = getattr(app, "state", None)

    @staticmethod
    def _is_trusted_local_client(host: str | None) -> bool:
        if host is None:
            return False
        if host in {"127.0.0.1", "::1"}:
            return True
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return False
        return address.is_loopback

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not settings.mcp_http_localhost_auth_bypass:
            await self._app(scope, receive, send)
            return

        client = scope.get("client")
        client_host = client[0] if client else None
        if not self._is_trusted_local_client(client_host):
            await self._app(scope, receive, send)
            return

        headers = list(scope.get("headers", []))
        has_auth = any(name.lower() == b"authorization" for name, _ in headers)
        if not has_auth:
            token = (
                settings.auth_execute_token
                if settings.mcp_http_localhost_bypass_scope == "execute"
                else settings.auth_agent_token
            )
            if token:
                headers.append((b"authorization", f"Bearer {token}".encode("utf-8")))
                scope = {**scope, "headers": headers}

        await self._app(scope, receive, send)


def build_secure_http_mcp_app(config=None):
    _verify_mcp_security_settings(config or get_settings())
    app = mcp.streamable_http_app()
    app.state.mcp_session_manager = mcp.session_manager
    return LocalhostMCPAuthBypassApp(app)


def set_active_trading_service(service: TradingService | None) -> None:
    global _active_trading_service
    _active_trading_service = service


@asynccontextmanager
async def current_trading_service():
    global _active_trading_service
    if _active_trading_service is None:
        async with _active_trading_service_lock:
            if _active_trading_service is None:
                service = TradingService(settings)
                await service.startup()
                _active_trading_service = service
                logger.info("Initialized persistent stdio trading service")
    assert _active_trading_service is not None
    yield _active_trading_service

READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

DIAGNOSTIC = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

EXECUTION_PREVIEW = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

EXECUTION = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)


@mcp.tool(
    name="trading_health_ready",
    title="Trading Bridge Readiness",
    description=(
        "Return detailed readiness for the trading bridge, including current IB Gateway "
        "connectivity state, the sanitized stage and category of the last connection failure, "
        "source build revision, configured host and port, client ID, and managed accounts "
        "visible through the current API session."
    ),
    annotations=DIAGNOSTIC,
    structured_output=True,
    meta={
        "category": "diagnostics",
        "risk_tier": "safe",
        "side_effects": "none",
    },
)
async def health_ready() -> ReadinessResponse:
    """Return detailed readiness for the trading bridge, including IB connectivity state and managed accounts."""
    require_mcp_scopes(DIAGNOSTICS_SCOPE)
    async with current_trading_service() as service:
        return await service.readiness()


@mcp.tool(
    name="trading_account_summary",
    title="Account Summary",
    description=(
        "Return the full Interactive Brokers account summary across account scopes and "
        "currencies. Use this to inspect buying power, net liquidation, cash balances, "
        "and other account-level risk and capital metrics."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "portfolio",
        "risk_tier": "safe",
        "side_effects": "none",
    },
)
async def account_summary() -> AccountSummaryResponse:
    """Return the full Interactive Brokers account summary payload across currencies and aggregate account scopes."""
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_account_summary()


@mcp.tool(
    name="trading_account_pnl",
    title="Account P&L",
    description=(
        "Observe a new account-level P&L callback from an IB subscription. Returns nullable "
        "values if none arrives; an account is required unless exactly one is managed."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "portfolio", "risk_tier": "safe", "side_effects": "opens_or_reuses_pnl_subscription"},
)
async def account_pnl(account: str | None = None, model_code: str = "") -> AccountPnLResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_account_pnl(account=account, model_code=model_code)


@mcp.tool(
    name="trading_symbol_pnl",
    title="Symbol P&L",
    description=(
        "Observe a new Interactive Brokers P&L callback for one qualified instrument. "
        "The tool resolves the contract, opens or reuses an IB single-position P&L "
        "subscription, and returns nullable fields if no callback arrives. Receipt time is local."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "portfolio", "risk_tier": "safe", "side_effects": "opens_or_reuses_pnl_subscription"},
)
async def symbol_pnl(
    symbol: str,
    account: str | None = None,
    model_code: str = "",
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> SymbolPnLResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_symbol_pnl(
            InstrumentContractSpec(
                instrument_type=instrument_type,
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            ),
            account=account,
            model_code=model_code,
        )


@mcp.tool(
    name="trading_pnl_subscriptions",
    title="P&L Subscriptions",
    description="Return active IB P&L subscriptions currently held by the bridge for diagnostics.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "diagnostics", "risk_tier": "safe", "side_effects": "none"},
)
async def pnl_subscriptions() -> PnLSubscriptionsResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_pnl_subscriptions()


@mcp.tool(name='trading_contract_pnl', title='Contract Position P&L',
          description='Observe P&L for one uniquely resolved broker position contract and managed account; data may be unavailable.',
          annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False), structured_output=True,
          meta={'category': 'portfolio', 'risk_tier': 'safe', 'side_effects': 'opens_or_reuses_pnl_subscription'})
async def contract_pnl(query: GenericContractPnLRequest) -> GenericContractPnLResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_generic_contract_pnl(query)


@mcp.tool(name='trading_cancel_pnl_subscription', title='Release P&L Subscription',
          description='Request release of a matching P&L subscription on this connection; this does not cancel orders.',
          annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False), structured_output=True,
          meta={'category': 'portfolio', 'risk_tier': 'low', 'side_effects': 'cancels_pnl_subscription'})
async def cancel_pnl_subscription(request: CancelPnLSubscriptionRequest) -> CancelPnLSubscriptionResponse:
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.cancel_pnl_subscription(request)


@mcp.tool(
    name="trading_account_risk_snapshot",
    title="Account Risk Snapshot",
    description=(
        "Return a compact risk-focused account summary with net liquidation, buying power, "
        "available funds, gross position value, open order count, and whether paper order "
        "submission is currently enabled."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "risk",
        "risk_tier": "safe",
        "side_effects": "none",
    },
)
async def account_risk_snapshot() -> AccountRiskSnapshotResponse:
    """Return a compact account-level risk summary optimized for trading decisions and sizing."""
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_account_risk_snapshot()


@mcp.tool(
    name="trading_portfolio_risk_snapshot",
    title="Portfolio Risk Snapshot",
    description="Return a portfolio-wide risk snapshot with estimated concentration and largest-position information.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "risk", "risk_tier": "safe", "side_effects": "none"},
)
async def portfolio_risk_snapshot() -> PortfolioRiskSnapshotResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_portfolio_risk_snapshot()


@mcp.tool(
    name="trading_positions",
    title="Positions",
    description=(
        "Return all current portfolio positions with account, symbol, exchange, currency, "
        "position size, and average cost. Use this before proposing hedges, exits, or "
        "new orders to avoid conflicting with current exposure."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "portfolio",
        "risk_tier": "safe",
        "side_effects": "none",
    },
)
async def positions() -> list[PositionResponse]:
    """Return all current portfolio positions with account, symbol, exchange, currency, position size, and average cost."""
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_positions()


@mcp.tool(
    name="trading_supported_instrument_types",
    title="Supported Instrument Types",
    description=(
        "List product adapters used by generic market quote, risk, and order paths (currently "
        "stocks and FX). This does not limit generic contract discovery, broker portfolio "
        "reads, contract quotes, or historical data. Read trading_contract_capabilities for "
        "per-security-type operations and limitations; conditional support does not imply "
        "broker entitlement or execution approval."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "meta", "risk_tier": "safe", "side_effects": "none"},
)
async def supported_instrument_types() -> SupportedInstrumentTypesResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_supported_instrument_types()


@mcp.tool(
    name="trading_news_providers",
    title="News Providers",
    description=(
        "Return the news providers currently available through the configured news backend. "
        "For the IB backend this reflects the connected account's API news entitlements."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "news", "risk_tier": "safe", "side_effects": "none"},
)
async def news_providers(source: str = "ib") -> NewsProvidersResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_news_providers(source=source),
            seconds=service.single_broker_request_timeout_seconds,
        )


@mcp.tool(
    name="trading_historical_news",
    title="Historical News",
    description=(
        "Fetch historical news headlines for a qualified instrument using the configured news "
        "backend. Supply a legacy stock/forex symbol or an IBKR conId for other contract types; "
        "provider entitlement is still required."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "news", "risk_tier": "safe", "side_effects": "none"},
)
async def historical_news(
    symbol: str = "",
    con_id: int | None = None,
    contract_sec_type: str = "",
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    provider_codes: list[str] | None = None,
    start_date_time: str = "",
    end_date_time: str = "",
    total_results: int = 20,
    source: str = "ib",
) -> HistoricalNewsResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_historical_news(
                HistoricalNewsRequest(
                    instrument_type=instrument_type,
                    symbol=symbol,
                    con_id=con_id,
                    contract_sec_type=contract_sec_type,
                    exchange=exchange,
                    currency=currency,
                    primary_exchange=primary_exchange,
                    provider_codes=provider_codes or [],
                    start_date_time=start_date_time,
                    end_date_time=end_date_time,
                    total_results=total_results,
                ),
                source=source,
            ),
            seconds=service.historical_request_timeout_seconds,
        )


@mcp.tool(
    name="trading_news_article",
    title="News Article",
    description=(
        "Fetch the body of one news article from the configured backend using a provider code "
        "and article identifier."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "news", "risk_tier": "safe", "side_effects": "none"},
)
async def news_article(
    provider_code: str,
    article_id: str,
    source: str = "ib",
) -> NewsArticleResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_news_article(
                provider_code=provider_code,
                article_id=article_id,
                source=source,
            ),
            seconds=service.single_broker_request_timeout_seconds,
        )


@mcp.tool(
    name="trading_connectivity_probe",
    title="Connectivity Probe",
    description=(
        "Report TCP reachability for every configured broker endpoint and whether the existing "
        "IB API session is connected. This is observational: it does not initiate or retry a "
        "broker session, submit orders, or change account state. Use it to distinguish network "
        "reachability from the current session handshake state."
    ),
    annotations=DIAGNOSTIC,
    structured_output=True,
    meta={
        "category": "diagnostics",
        "risk_tier": "safe",
        "side_effects": "none",
    },
)
async def connectivity_probe() -> ConnectivityProbeResponse:
    """Run a low-level connectivity probe that distinguishes raw TCP reachability from successful IB API handshake readiness."""
    require_mcp_scopes(DIAGNOSTICS_SCOPE)
    async with current_trading_service() as service:
        return await service.probe()


@mcp.tool(
    name="trading_open_orders",
    title="Open Orders",
    description=(
        "Return all currently open orders and active trades visible through the current "
        "IB API session, including identifiers, side, quantity, order type, exchange, "
        "and current broker-reported status."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "orders",
        "risk_tier": "safe",
        "side_effects": "none",
    },
)
async def open_orders() -> list[OpenOrderResponse]:
    """Return all currently open orders and active trades visible through the current IB API session."""
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_open_orders()


@mcp.tool(
    name="trading_recent_executions",
    title="Recent Executions",
    description="Return account-scoped cached fills only; an empty result does not establish complete broker history or final order status.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "orders", "risk_tier": "safe", "side_effects": "none"},
)
async def recent_executions(account: str | None = None) -> list[ExecutionReportResponse]:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_recent_executions(requested_account=account)


@mcp.tool(
    name="trading_broker_execution_snapshot",
    title="Broker Execution Snapshot",
    description="Request account-scoped broker executions; history may be incomplete and cannot authorize trading.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "orders", "risk_tier": "safe", "side_effects": "none"},
)
async def broker_execution_snapshot(account: str | None = None) -> BrokerExecutionSnapshot:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_broker_execution_snapshot(requested_account=account)


@mcp.tool(
    name="trading_daily_exposure",
    title="Daily Exposure Ledger",
    description="Read local gross fills and reservations for a broker account. Not reconciled or an execution authorization.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "risk", "risk_tier": "safe", "side_effects": "none"},
)
async def daily_exposure(account: str | None = None) -> DailyExposureReadResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_daily_exposure_read(requested_account=account)


@mcp.tool(
    name="trading_broker_ledger_comparison",
    title="Broker Ledger Comparison",
    description="Compare a bounded account-scoped broker execution observation with local ledger evidence; IDs are omitted and this never reconciles or authorizes trading.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "orders", "risk_tier": "safe", "side_effects": "none"},
)
async def broker_ledger_comparison(account: str | None = None) -> BrokerLedgerComparisonResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_broker_ledger_comparison(requested_account=account)


@mcp.tool(
    name="trading_legacy_missing_audit",
    title="Legacy Missing Order Audit",
    description="Count historical broker-missing claims without inferring final order status.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "orders", "risk_tier": "safe", "side_effects": "none"},
)
async def legacy_missing_audit() -> LegacyMissingAuditResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_legacy_missing_audit()


@mcp.tool(
    name="trading_legacy_fill_audit",
    title="Legacy Fill Audit",
    description="Count legacy fill claims and repeated payloads without exposing identifiers or claiming reconciliation.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "orders", "risk_tier": "safe", "side_effects": "none"},
)
async def legacy_fill_audit() -> LegacyFillAuditResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_legacy_fill_audit()


@mcp.tool(
    name="trading_order_history",
    title="Order History",
    description="Return durable local order lifecycle history. Older broker_fill entries may incorrectly label partial executions as Filled and require broker verification.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "orders", "risk_tier": "safe", "side_effects": "none"},
)
async def order_history(limit: int = 50, symbol: str | None = None) -> list[OrderLifecycleEventResponse]:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_order_history(limit=limit, symbol=symbol)


@mcp.tool(
    name="trading_position_history",
    title="Position History",
    description="Return durable position snapshots recorded by the service so agents can inspect how exposure changed over time.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "portfolio", "risk_tier": "safe", "side_effects": "none"},
)
async def position_history(limit: int = 50, symbol: str | None = None) -> list[PositionSnapshotResponse]:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_position_history(limit=limit, symbol=symbol)


@mcp.tool(
    name="trading_recent_audit_events",
    title="Recent Audit Events",
    description="Return recent durable trading audit events recorded by the service.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "audit", "risk_tier": "safe", "side_effects": "none"},
)
async def recent_audit_events(limit: int = 50) -> list[AuditEventResponse]:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_recent_audit_events(limit=limit)


@mcp.tool(
    name="trading_audit_behavior_summary",
    title="Audit Behavior Summary",
    description="Summarize recent audit activity so agents or operators can inspect behavior by agent, run, strategy, or request source without querying raw events manually.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "audit", "risk_tier": "safe", "side_effects": "none"},
)
async def audit_behavior_summary(
    limit: int = 500,
    breakdown_by: Literal["agent_id", "run_id", "strategy_id", "request_source"] | None = None,
) -> AuditBehaviorSummaryResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_audit_behavior_summary(limit=limit, breakdown_by=breakdown_by)


@mcp.tool(
    name="trading_order_status",
    title="Order Status",
    description="Inspect cached open trades and executions by account, API client and order ID. Ambiguous identity fails closed; missing data does not prove a final state.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "orders", "risk_tier": "safe", "side_effects": "none"},
)
async def order_status(order_id: str, account: str | None = None, client_id: int | None = None) -> OrderStatusResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_order_status(order_id, requested_account=account, client_id=client_id)


@mcp.tool(
    name="trading_execution_quality",
    title="Execution Quality",
    description="Summarize identified cached fills; execution quality and slippage remain unknown without a verified execution-time benchmark.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "orders", "risk_tier": "safe", "side_effects": "none"},
)
async def execution_quality(order_id: str, account: str | None = None, client_id: int | None = None) -> ExecutionQualityResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_execution_quality(order_id, requested_account=account, client_id=client_id)


@mcp.tool(
    name="trading_qualify_contract",
    title="Qualify Instrument Contract",
    description=(
        "Resolve and validate a contract using the current product adapter. This is the "
        "generic contract entrypoint for supported products, including stocks and forex."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "contracts", "risk_tier": "safe", "side_effects": "none"},
)
async def qualify_contract(
    instrument_type: InstrumentType = InstrumentType.STOCK,
    symbol: str = "",
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> QualifiedContractResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.qualify_instrument(
            InstrumentContractSpec(
                instrument_type=instrument_type,
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            )
        )


@mcp.tool(
    name="trading_qualify_stock_contract",
    title="Qualify Stock Contract",
    description=(
        "Resolve and validate a stock contract before requesting quotes or placing "
        "orders. This is a stock-specific compatibility wrapper; prefer "
        "trading_qualify_contract for the generic multi-product interface."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "contracts",
        "risk_tier": "safe",
        "side_effects": "none",
    },
)
async def qualify_stock_contract(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> QualifiedStockContractResponse:
    """Resolve and validate a stock contract. Compatibility wrapper for the generic contract tool."""
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.qualify_symbol(
            symbol=symbol,
            exchange=exchange,
            currency=currency,
            primary_exchange=primary_exchange,
        )


@mcp.tool(
    name="trading_market_quote",
    title="Instrument Quote",
    description=(
        "Fetch a market quote using the current product adapter. This is the generic quote "
        "entrypoint for supported products, including stocks and forex. `quote_available` may "
        "reflect last or close data only; inspect `has_two_sided_market` before treating it as a bid/ask quote."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "market_data",
        "risk_tier": "safe",
        "side_effects": "none",
        "fallback_behavior": "live_then_delayed",
    },
)
async def market_quote(
    instrument_type: InstrumentType = InstrumentType.STOCK,
    symbol: str = "",
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> MarketQuoteResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_market_quote(
                InstrumentContractSpec(
                    instrument_type=instrument_type,
                    symbol=symbol,
                    exchange=exchange,
                    currency=currency,
                    primary_exchange=primary_exchange,
                )
            ),
            seconds=service.quote_total_timeout_seconds,
        )


@mcp.tool(
    name="trading_stock_quote",
    title="Stock Quote",
    description=(
        "Fetch a stock quote from Interactive Brokers. This is a stock-specific "
        "compatibility wrapper; prefer trading_market_quote for the generic multi-product "
        "interface. The tool first attempts live market data and falls back to delayed data."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "market_data",
        "risk_tier": "safe",
        "side_effects": "none",
        "fallback_behavior": "live_then_delayed",
    },
)
async def stock_quote(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> MarketQuoteResponse:
    """Fetch a stock quote. Compatibility wrapper for the generic quote tool."""
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_stock_quote(
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            ),
            seconds=service.quote_total_timeout_seconds,
        )


@mcp.tool(
    name="trading_instrument_snapshot",
    title="Instrument Snapshot",
    description=(
        "Return a decision-ready market snapshot using the current product adapter. This is "
        "the generic snapshot entrypoint for supported products, including stocks and forex."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "market_data",
        "risk_tier": "safe",
        "side_effects": "none",
        "fallback_behavior": "live_then_delayed",
    },
)
async def instrument_snapshot(
    instrument_type: InstrumentType = InstrumentType.STOCK,
    symbol: str = "",
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> MarketSnapshotResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_instrument_snapshot(
                InstrumentContractSpec(
                    instrument_type=instrument_type,
                    symbol=symbol,
                    exchange=exchange,
                    currency=currency,
                    primary_exchange=primary_exchange,
                )
            ),
            seconds=service.quote_total_timeout_seconds,
        )


@mcp.tool(
    name="trading_market_snapshot",
    title="Market Snapshot",
    description=(
        "Return a decision-ready market snapshot for one stock symbol. This is a "
        "stock-specific compatibility wrapper; prefer trading_instrument_snapshot for the "
        "generic multi-product interface."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "market_data",
        "risk_tier": "safe",
        "side_effects": "none",
        "fallback_behavior": "live_then_delayed",
    },
)
async def market_snapshot(
    symbol: str,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> MarketSnapshotResponse:
    """Return a richer one-shot market snapshot for a stock. Compatibility wrapper for the generic snapshot tool."""
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_market_snapshot(
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            ),
            seconds=service.quote_total_timeout_seconds,
        )


@mcp.tool(
    name="trading_historical_bars",
    title="Historical Bars",
    description=(
        "Fetch raw historical OHLCV-style bars for an instrument using the current product "
        "adapter. This is the generic time-series entrypoint for future multi-product expansion."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "market_data", "risk_tier": "safe", "side_effects": "none"},
)
async def historical_bars(
    symbol: str,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    timeframe: str = "5 mins",
    duration: str = "1 D",
    what_to_show: str = "TRADES",
    use_rth: bool = True,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> HistoricalBarsResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_historical_bars(
                InstrumentContractSpec(
                    instrument_type=instrument_type,
                    symbol=symbol,
                    exchange=exchange,
                    currency=currency,
                    primary_exchange=primary_exchange,
                ),
                timeframe=timeframe,
                duration=duration,
                what_to_show=what_to_show,
                use_rth=use_rth,
            ),
            seconds=service.historical_total_timeout_seconds(1),
        )


@mcp.tool(
    name="trading_multi_timeframe_bars",
    title="Multi-Timeframe Bars",
    description=(
        "Fetch a standard multi-timeframe raw bar bundle so agents can reason over short, "
        "medium, and daily structure without making multiple market-data calls."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "market_data", "risk_tier": "safe", "side_effects": "none"},
)
async def multi_timeframe_bars(
    symbol: str,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    what_to_show: str = "TRADES",
    use_rth: bool = True,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> MultiTimeframeBarsResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_multi_timeframe_bars(
                InstrumentContractSpec(
                    instrument_type=instrument_type,
                    symbol=symbol,
                    exchange=exchange,
                    currency=currency,
                    primary_exchange=primary_exchange,
                ),
                what_to_show=what_to_show,
                use_rth=use_rth,
            ),
            seconds=service.historical_total_timeout_seconds(4),
        )


@mcp.tool(
    name="trading_level_map",
    title="Level Map",
    description=(
        "Summarize returned historical bar ranges and prior bars. Session coverage, current "
        "prices and session VWAP are not verified; the tool does not classify patterns."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "market_data", "risk_tier": "safe", "side_effects": "none"},
)
async def level_map(
    symbol: str,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    intraday_timeframe: str = "5 mins",
    intraday_duration: str = "1 D",
    daily_duration: str = "10 D",
    what_to_show: str = "TRADES",
    use_rth: bool = True,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> LevelMapResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await _with_market_data_timeout(
            service.get_level_map(
                InstrumentContractSpec(
                    instrument_type=instrument_type,
                    symbol=symbol,
                    exchange=exchange,
                    currency=currency,
                    primary_exchange=primary_exchange,
                ),
                intraday_timeframe=intraday_timeframe,
                intraday_duration=intraday_duration,
                daily_duration=daily_duration,
                what_to_show=what_to_show,
                use_rth=use_rth,
            ),
            seconds=service.historical_total_timeout_seconds(2),
        )


@mcp.tool(
    name="trading_market_session_status",
    title="Market Session Status",
    description="Inspect an indicative broker schedule for a specific contract ID and exchange; without both, session state is unknown. Does not authorize orders.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "market_data", "risk_tier": "safe", "side_effects": "none"},
)
async def market_session_status(con_id: Annotated[int, Field(strict=True, gt=0, lt=2147483647)] | None = None, exchange: str | None = None) -> MarketSessionStatusResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_market_session_status(con_id=con_id, exchange=exchange)


@mcp.tool(
    name="trading_symbol_exposure",
    title="Symbol Exposure",
    description=(
        "Return current portfolio and open-order exposure for a symbol so an agent can "
        "see whether it is adding to a long, reducing a long, opening a short, or stacking "
        "duplicate open orders."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "risk",
        "risk_tier": "safe",
        "side_effects": "none",
    },
)
async def symbol_exposure(
    symbol: str,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> SymbolExposureResponse:
    """Return position plus open-order exposure for one supported instrument."""
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_symbol_exposure(
            instrument_type=instrument_type,
            symbol=symbol,
            exchange=exchange,
            currency=currency,
            primary_exchange=primary_exchange,
        )


@mcp.tool(
    name="trading_order_conflicts",
    title="Order Conflicts",
    description="Detect duplicate-order and exposure conflicts for a proposed order before execution.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "risk", "risk_tier": "safe", "side_effects": "none"},
)
async def order_conflicts(
    symbol: str,
    action: str,
    quantity: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> SymbolConflictResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_order_conflicts(
            instrument_type=instrument_type,
            symbol=symbol,
            action=action,
            quantity=quantity,
            exchange=exchange,
            currency=currency,
            primary_exchange=primary_exchange,
        )


@mcp.tool(
    name="trading_cash_sizing_advisor",
    title="Cash Sizing Advisor",
    description=(
        "Convert a cash budget or a percentage of buying power or net liquidation into a "
        "maximum whole-share quantity at a given reference price. Use this before preview "
        "or execution to avoid naive position sizing."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "sizing",
        "risk_tier": "safe",
        "side_effects": "none",
    },
)
async def cash_sizing_advisor(
    symbol: str,
    reference_price: float,
    budget_type: str,
    budget_value: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    current_position: float = 0,
    currency: str = "USD",
) -> CashSizingResponse:
    """Convert a sizing budget into a maximum whole-share quantity using current account metrics."""
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_cash_sizing(
            CashSizingRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                currency=currency,
                reference_price=reference_price,
                budget_type=budget_type,
                budget_value=budget_value,
                current_position=current_position,
            )
        )


@mcp.tool(
    name="trading_preview_market_order",
    title="Preview Market Order",
    description=(
        "Preview a market order against service guardrails without sending anything to "
        "Interactive Brokers. Use this before any execution step to validate quantity, "
        "order type, and current configuration constraints."
    ),
    annotations=EXECUTION_PREVIEW,
    structured_output=True,
    meta={
        "category": "execution_preview",
        "risk_tier": "medium",
        "side_effects": "none",
        "requires_confirmation": False,
    },
)
async def preview_market_order(
    symbol: str,
    action: str,
    quantity: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
) -> OrderPreviewResponse:
    """Preview a market order against trading guardrails without submitting anything to IB. Use this before any execution request."""
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.preview_order(
            OrderPreviewRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                action=action,
                quantity=quantity,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
                order_type="MKT",
                time_in_force="DAY",
            )
        )


@mcp.tool(
    name="trading_preview_open_position",
    title="Preview Open Position",
    description="Preview a trader-native long or short position entry using the service guardrails and execution advisor.",
    annotations=EXECUTION_PREVIEW,
    structured_output=True,
    meta={"category": "execution_preview", "risk_tier": "medium", "side_effects": "none"},
)
async def preview_open_position(
    symbol: str,
    side: str,
    quantity: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    entry_order_type: str = "MKT",
    limit_price: float | None = None,
    stop_price: float | None = None,
    take_profit_price: float | None = None,
    entry_limit_price: float | None = None,
    time_in_force: str = "DAY",
    requester: str | None = None,
    approval_mode: str = "policy",
    client_request_id: str | None = None,
) -> PositionActionPlanResponse:
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.preview_open_position(
            OpenPositionRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                side=side,
                quantity=quantity,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
                entry_order_type=entry_order_type,
                limit_price=limit_price,
                stop_price=stop_price,
                take_profit_price=take_profit_price,
                entry_limit_price=entry_limit_price,
                time_in_force=time_in_force,
                requester=requester,
                approval_mode=approval_mode,
                client_request_id=client_request_id,
            )
        )


@mcp.tool(
    name="trading_submit_open_position",
    title="Submit Open Position",
    description="Submit a trader-native long or short position entry through the guarded execution path.",
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "execution", "risk_tier": "high", "side_effects": "submits_broker_order"},
)
async def submit_open_position(
    symbol: str,
    side: str,
    quantity: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    entry_order_type: str = "MKT",
    limit_price: float | None = None,
    stop_price: float | None = None,
    take_profit_price: float | None = None,
    entry_limit_price: float | None = None,
    time_in_force: str = "DAY",
    requester: str | None = None,
    approval_mode: str = "policy",
    client_request_id: str | None = None,
) -> OrderSubmissionResponse:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.submit_open_position(
            OpenPositionRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                side=side,
                quantity=quantity,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
                entry_order_type=entry_order_type,
                limit_price=limit_price,
                stop_price=stop_price,
                take_profit_price=take_profit_price,
                entry_limit_price=entry_limit_price,
                time_in_force=time_in_force,
                requester=requester,
                approval_mode=approval_mode,
                client_request_id=client_request_id,
            )
        )


@mcp.tool(
    name="trading_preview_reduce_position",
    title="Preview Reduce Position",
    description="Preview a safe, price-controlled reduction of an existing position.",
    annotations=EXECUTION_PREVIEW,
    structured_output=True,
    meta={"category": "execution_preview", "risk_tier": "medium", "side_effects": "none"},
)
async def preview_reduce_position(
    symbol: str,
    quantity: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    time_in_force: str = "DAY",
    client_request_id: str | None = None,
) -> PositionActionPlanResponse:
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.preview_reduce_position(
            ReducePositionRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                quantity=quantity,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
                time_in_force=time_in_force,
                client_request_id=client_request_id,
            )
        )


@mcp.tool(
    name="trading_submit_reduce_position",
    title="Submit Reduce Position",
    description="Submit a safe, price-controlled reduction of an existing position.",
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "execution", "risk_tier": "high", "side_effects": "submits_broker_order"},
)
async def submit_reduce_position(
    symbol: str,
    quantity: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    time_in_force: str = "DAY",
    client_request_id: str | None = None,
) -> OrderSubmissionResponse:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.submit_reduce_position(
            ReducePositionRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                quantity=quantity,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
                time_in_force=time_in_force,
                client_request_id=client_request_id,
            )
        )


@mcp.tool(
    name="trading_preview_position_exit_oca",
    title="Preview OCA Pair Risk",
    description="Observe each OCA leg and an independent-fill scenario; this never authorizes submission.",
    annotations=EXECUTION_PREVIEW,
    structured_output=True,
    meta={"category": "execution_preview", "risk_tier": "medium", "side_effects": "none"},
)
async def preview_position_exit_oca(
    symbol: str, quantity: float, take_profit_price: float, stop_loss_price: float,
    instrument_type: InstrumentType = InstrumentType.STOCK, exchange: str = "SMART", currency: str = "USD",
    primary_exchange: str | None = None, time_in_force: str = "DAY",
) -> OcaPairRiskPreviewResponse:
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.preview_position_exit_oca(PositionExitOcaRequest(
            instrument_type=instrument_type, symbol=symbol, quantity=quantity,
            take_profit_price=take_profit_price, stop_loss_price=stop_loss_price,
            exchange=exchange, currency=currency, primary_exchange=primary_exchange,
            time_in_force=time_in_force))


@mcp.tool(
    name="trading_create_oca_pair_approval_mandate",
    title="Request OCA Pair Approval",
    description="Create a pending exact Paper OCA pair approval request; it cannot authorize submission.",
    annotations=EXECUTION_PREVIEW,
    structured_output=True,
    meta={"category": "approval", "risk_tier": "medium", "side_effects": "creates_approval_mandate"},
)
async def create_oca_pair_approval_mandate(
    symbol: str, quantity: float, take_profit_price: float, stop_loss_price: float, client_request_id: str,
    instrument_type: InstrumentType = InstrumentType.STOCK, exchange: str = "SMART", currency: str = "USD",
    primary_exchange: str | None = None, time_in_force: str = "DAY", expires_in_seconds: int | None = None,
    requester: str | None = None,
) -> ApprovalMandateResponse:
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.create_oca_pair_approval_mandate(OcaPairApprovalRequest(
            order=PositionExitOcaRequest(instrument_type=instrument_type, symbol=symbol, quantity=quantity,
                take_profit_price=take_profit_price, stop_loss_price=stop_loss_price, exchange=exchange,
                currency=currency, primary_exchange=primary_exchange, time_in_force=time_in_force,
                client_request_id=client_request_id, requester=requester), expires_in_seconds=expires_in_seconds))


@mcp.tool(
    name="trading_submit_position_exit_oca",
    title="Submit Position Exit OCA",
    description=(
        "OCA submission through this MCP tool is disabled pending connected Paper verification of both-leg "
        "broker acknowledgement and recovery behavior. Pair-risk previews and approval scopes are "
        "non-authorizing. Manage existing orders through TWS or Gateway."
    ),
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "execution", "risk_tier": "high", "side_effects": "submits_broker_order"},
)
async def submit_position_exit_oca(
    symbol: str,
    quantity: float,
    take_profit_price: float,
    stop_loss_price: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    time_in_force: str = "DAY",
    requester: str | None = None,
    client_request_id: str | None = None,
) -> OrderSubmissionResponse:
    require_mcp_scopes(EXECUTE_SCOPE)
    raise TradingValidationError(
        "OCA submission through MCP is disabled pending connected Paper verification of both-leg "
        "broker acknowledgements and recovery behavior; manage existing orders through TWS or Gateway"
    )


@mcp.tool(
    name="trading_policy_profile",
    title="Trading Policy Profile",
    description=(
        "Return the active trading policy thresholds and execution controls for the current "
        "paper or live mode, including notional caps, spread rules, approval requirements, "
        "order-submission enablement, and whether guardrails may proceed without a usable quote."
    ),
    annotations=READ_ONLY,
    structured_output=True,
    meta={
        "category": "risk_controls",
        "risk_tier": "safe",
        "side_effects": "none",
    },
)
async def policy_profile() -> PolicyProfileResponse:
    require_mcp_scopes(READ_SCOPE)
    async with current_trading_service() as service:
        return await service.get_policy_profile()


@mcp.tool(
    name="trading_execution_guardrails",
    title="Execution Guardrails",
    description=(
        "Evaluate a proposed order against service-level guardrails, current market quality, "
        "existing exposure, and open-order conflicts. Use this before any execution request."
    ),
    annotations=EXECUTION_PREVIEW,
    structured_output=True,
    meta={
        "category": "risk_controls",
        "risk_tier": "medium",
        "side_effects": "none",
    },
)
async def execution_guardrails(
    symbol: str,
    action: str,
    quantity: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    order_type: str = "MKT",
    limit_price: float | None = None,
    stop_price: float | None = None,
    take_profit_price: float | None = None,
    entry_limit_price: float | None = None,
    time_in_force: str = "DAY",
    requester: str | None = None,
    approval_mode: str = "policy",
) -> ExecutionGuardrailsResponse:
    """Check a proposed order against guardrails, market quality, and existing exposure."""
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.get_execution_guardrails(
            OrderPreviewRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                action=action,
                quantity=quantity,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
                order_type=order_type,
                limit_price=limit_price,
                stop_price=stop_price,
                take_profit_price=take_profit_price,
                entry_limit_price=entry_limit_price,
                time_in_force=time_in_force,
                requester=requester,
                approval_mode=approval_mode,
            )
        )


@mcp.tool(
    name="trading_order_advisor",
    title="Order Advisor",
    description=(
        "Recommend whether a proposed order should be market or limit based on quote "
        "quality, spread, delayed versus live data, and current guardrails. This tool is "
        "instrument-aware through instrument_type for supported products."
    ),
    annotations=EXECUTION_PREVIEW,
    structured_output=True,
    meta={
        "category": "execution_advice",
        "risk_tier": "medium",
        "side_effects": "none",
    },
)
async def order_advisor(
    symbol: str,
    action: str,
    quantity: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    order_type: str = "MKT",
    limit_price: float | None = None,
    stop_price: float | None = None,
    take_profit_price: float | None = None,
    entry_limit_price: float | None = None,
    time_in_force: str = "DAY",
    requester: str | None = None,
    approval_mode: str = "policy",
) -> OrderAdvisorResponse:
    """Recommend a safer execution style for a proposed order based on current market conditions."""
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.advise_order(
            OrderPreviewRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                action=action,
                quantity=quantity,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
                order_type=order_type,
                limit_price=limit_price,
                stop_price=stop_price,
                take_profit_price=take_profit_price,
                entry_limit_price=entry_limit_price,
                time_in_force=time_in_force,
                requester=requester,
                approval_mode=approval_mode,
            )
        )


@mcp.tool(
    name="trading_trade_candidate_evaluation",
    title="Trade Candidate Evaluation",
    description="Run market snapshot, exposure, guardrails, and advice in one decision-ready evaluation.",
    annotations=EXECUTION_PREVIEW,
    structured_output=True,
    meta={"category": "execution_advice", "risk_tier": "medium", "side_effects": "none"},
)
async def trade_candidate_evaluation(
    symbol: str,
    action: str,
    quantity: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    order_type: str = "MKT",
    limit_price: float | None = None,
    stop_price: float | None = None,
    take_profit_price: float | None = None,
    entry_limit_price: float | None = None,
    time_in_force: str = "DAY",
    requester: str | None = None,
    approval_mode: str = "policy",
) -> TradeCandidateEvaluationResponse:
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.evaluate_trade_candidate(
            OrderPreviewRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                action=action,
                quantity=quantity,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
                order_type=order_type,
                limit_price=limit_price,
                stop_price=stop_price,
                take_profit_price=take_profit_price,
                entry_limit_price=entry_limit_price,
                time_in_force=time_in_force,
                requester=requester,
                approval_mode=approval_mode,
            )
        )


@mcp.tool(
    name="trading_submit_order",
    title="Submit Order",
    description=(
        "Submit a guarded paper order through Interactive Brokers only when order "
        "submission has been explicitly enabled in service configuration. Supports core "
        "order types such as MKT, LMT, and STP. This tool is side-effecting and should "
        "only be used after guardrails and preview succeed."
    ),
    annotations=EXECUTION,
    structured_output=True,
    meta={
        "category": "execution",
        "risk_tier": "high",
        "side_effects": "submits_broker_order",
        "requires_confirmation": True,
        "paper_trading_only_by_default": True,
    },
)
async def submit_order(
    symbol: str,
    action: str,
    quantity: float,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    order_type: str = "MKT",
    limit_price: float | None = None,
    stop_price: float | None = None,
    take_profit_price: float | None = None,
    entry_limit_price: float | None = None,
    time_in_force: str = "DAY",
    requester: str | None = None,
    approval_mode: str = "policy",
    client_request_id: str | None = None,
) -> OrderSubmissionResponse:
    """Submit a guarded paper order using the configured execution policy and core supported order types."""
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.submit_order(
            OrderPreviewRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                action=action,
                quantity=quantity,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
                order_type=order_type,
                limit_price=limit_price,
                stop_price=stop_price,
                take_profit_price=take_profit_price,
                entry_limit_price=entry_limit_price,
                time_in_force=time_in_force,
                requester=requester,
                approval_mode=approval_mode,
                client_request_id=client_request_id,
            )
        )


@mcp.tool(
    name="trading_create_approval_mandate",
    title="Create Approval Mandate",
    description="Create a reusable approval mandate so one approval can authorize multiple matching order submissions.",
    annotations=EXECUTION_PREVIEW,
    structured_output=True,
    meta={"category": "approval", "risk_tier": "medium", "side_effects": "creates_approval_mandate"},
)
async def create_approval_mandate(
    max_order_notional: float,
    contract_ids: list[Annotated[int, Field(strict=True, gt=0, lt=2147483647)]],
    max_uses: int = 1,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    target_mode: str = "paper",
    symbols: list[str] | None = None,
    actions: list[str] | None = None,
    expires_in_seconds: int | None = None,
    requester: str | None = None,
    request_source: str | None = None,
    agent_id: str | None = None,
    run_id: str | None = None,
    strategy_id: str | None = None,
) -> ApprovalMandateResponse:
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.create_approval_mandate(
            ApprovalMandateRequest(
                instrument_type=instrument_type,
                target_mode=target_mode,
                symbols=symbols or [],
                contract_ids=contract_ids,
                actions=actions or [],
                max_order_notional=max_order_notional,
                max_uses=max_uses,
                expires_in_seconds=expires_in_seconds,
                requester=requester,
                request_source=request_source,
                agent_id=agent_id,
                run_id=run_id,
                strategy_id=strategy_id,
            )
        )


@mcp.tool(
    name="trading_get_approval_mandate",
    title="Get Approval Mandate",
    description="Fetch an approval mandate by id, including any non-authorizing OCA pair scope.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "approval", "risk_tier": "safe", "side_effects": "none"},
)
async def get_approval_mandate(mandate_id: str) -> ApprovalMandateResponse:
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.get_approval_mandate(mandate_id)


@mcp.tool(
    name="trading_approve_mandate",
    title="Approve Mandate",
    description="Approve a mandate. OCA pair scopes do not enable OCA submission or authorize execution.",
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "approval", "risk_tier": "high", "side_effects": "approves_approval_mandate"},
)
async def approve_mandate(mandate_id: str, actor: str | None = None, note: str | None = None) -> ApprovalMandateResponse:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.approve_mandate(mandate_id, ApprovalDecisionRequest(actor=actor, note=note))


@mcp.tool(
    name="trading_reject_mandate",
    title="Reject Mandate",
    description="Reject a pending reusable approval mandate.",
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "approval", "risk_tier": "high", "side_effects": "rejects_approval_mandate"},
)
async def reject_mandate(mandate_id: str, actor: str | None = None, note: str | None = None) -> ApprovalMandateResponse:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.reject_mandate(mandate_id, ApprovalDecisionRequest(actor=actor, note=note))


@mcp.tool(
    name="trading_revoke_mandate",
    title="Revoke Mandate",
    description="Revoke an approved or pending approval mandate before all uses are consumed.",
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "approval", "risk_tier": "high", "side_effects": "revokes_approval_mandate"},
)
async def revoke_mandate(mandate_id: str, actor: str | None = None, note: str | None = None) -> ApprovalMandateResponse:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.revoke_mandate(mandate_id, ApprovalDecisionRequest(actor=actor, note=note))


@mcp.tool(
    name="trading_cancel_order",
    title="Cancel Order",
    description="Request cancellation of a visible order in the verified paper account; confirm the final status with the broker.",
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "execution", "risk_tier": "high", "side_effects": "cancels_broker_order"},
)
async def cancel_order(order_id: str) -> OrderCancellationResponse:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.cancel_order(order_id)


@mcp.tool(
    name="trading_cancel_all_open_orders",
    title="Cancel All Open Orders",
    description="Request cancellation of visible orders in the verified paper account, including protective orders; confirm final status with the broker.",
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "execution", "risk_tier": "high", "side_effects": "cancels_multiple_broker_orders"},
)
async def cancel_all_open_orders() -> CancelAllOrdersResponse:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.cancel_all_open_orders()


@mcp.tool(
    name="trading_flatten_all_positions",
    title="Flatten All Positions",
    description="Request price-controlled close orders for visible non-zero positions. Orders can remain unfilled; inspect the broker after success or failure, including for partial submissions.",
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "execution", "risk_tier": "high", "side_effects": "submits_multiple_broker_close_orders"},
)
async def flatten_all_positions() -> list[OrderSubmissionResponse]:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.flatten_all_positions()


@mcp.tool(
    name="trading_close_symbol_position",
    title="Close Symbol Position",
    description="Submit a price-controlled limit order to flatten the current position in one supported instrument.",
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "execution", "risk_tier": "high", "side_effects": "submits_broker_close_order"},
)
async def close_symbol_position(
    symbol: str,
    instrument_type: InstrumentType = InstrumentType.STOCK,
    exchange: str = "SMART",
    currency: str = "USD",
    primary_exchange: str | None = None,
    time_in_force: str = "DAY",
    client_request_id: str | None = None,
) -> OrderSubmissionResponse:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.close_symbol_position(
            ClosePositionRequest(
                instrument_type=instrument_type,
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
                time_in_force=time_in_force,
                client_request_id=client_request_id,
            )
        )


@mcp.tool(
    name="trading_preview_replacement",
    title="Observe proposed order replacement",
    description="Read a scoped open stock order and compare proposed fields. This cannot authorize or modify an order.",
    annotations=READ_ONLY,
    structured_output=True,
    meta={"category": "orders", "risk_tier": "safe", "side_effects": "none"},
)
async def preview_replacement(
    order_id: str, quantity: float | None = None, limit_price: float | None = None,
    stop_price: float | None = None, time_in_force: str | None = None,
) -> ReplacementObservation:
    require_mcp_scopes(PREVIEW_SCOPE)
    async with current_trading_service() as service:
        return await service.preview_replacement(OrderReplaceRequest(
            order_id=order_id, quantity=quantity, limit_price=limit_price,
            stop_price=stop_price, time_in_force=time_in_force,
        ))


@mcp.tool(
    name="trading_replace_order",
    title="Replace Order",
    description="Order replacement is temporarily blocked pending verified broker acknowledgements and risk checks.",
    annotations=EXECUTION,
    structured_output=True,
    meta={"category": "execution", "risk_tier": "high", "side_effects": "modifies_broker_order"},
)
async def replace_order(
    order_id: str,
    quantity: float | None = None,
    limit_price: float | None = None,
    stop_price: float | None = None,
    time_in_force: str | None = None,
    client_request_id: str | None = None,
) -> OrderSubmissionResponse:
    require_mcp_scopes(EXECUTE_SCOPE)
    async with current_trading_service() as service:
        return await service.replace_order(
            OrderReplaceRequest(
                order_id=order_id,
                quantity=quantity,
                limit_price=limit_price,
                stop_price=stop_price,
                time_in_force=time_in_force,
                client_request_id=client_request_id,
            )
        )


@mcp.tool(
    name="trading_observe_unresolved_submission",
    title="Observe an unresolved submission",
    description="Look for matching cached broker orders and fills; absence is not proof and this cannot clear the attempt.",
    annotations=DIAGNOSTIC,
    structured_output=True,
)
async def observe_unresolved_submission(request_id: str) -> SubmissionBrokerObservation:
    require_mcp_scopes(DIAGNOSTICS_SCOPE)
    async with current_trading_service() as service:
        return await service.observe_unresolved_submission(request_id)


@mcp.tool(
    name="trading_unresolved_submissions",
    title="Inspect unresolved broker submissions",
    description="Inspect durable attempts that require broker verification; this tool cannot clear them.",
    annotations=DIAGNOSTIC,
    structured_output=True,
)
async def unresolved_submissions() -> UnresolvedSubmissionIntentsResponse:
    require_mcp_scopes(DIAGNOSTICS_SCOPE)
    async with current_trading_service():
        return submission_journal.unresolved()


@mcp.tool(
    name="trading_reconcile_broker_state",
    title="Reconcile Broker State",
    description="Compare broker open orders and positions against the local durable lifecycle history to detect drift and unknown state.",
    annotations=DIAGNOSTIC,
    structured_output=True,
    meta={"category": "diagnostics", "risk_tier": "safe", "side_effects": "none"},
)
async def reconcile_broker_state() -> BrokerReconciliationResponse:
    require_mcp_scopes(DIAGNOSTICS_SCOPE)
    async with current_trading_service() as service:
        return await service.reconcile_broker_state()


def main() -> None:
    from app.core.security import stdio_transport_context
    configure_logging(
        settings.log_level,
        log_path=settings.resolved_log_path(),
        max_bytes=settings.log_max_bytes,
        backup_count=settings.log_backup_count,
    )
    logger.info(
        "Starting ib-bridge stdio MCP env=%s gateway=%s[%s/%s] tws=%s[%s/%s] client_id=%s auto_connect=%s",
        settings.env,
        settings.ib_gateway_host,
        settings.ib_gateway_paper_port,
        settings.ib_gateway_live_port,
        settings.ib_tws_host,
        settings.ib_tws_paper_port,
        settings.ib_tws_live_port,
        settings.ib_client_id,
        settings.auto_connect_on_startup,
    )
    with stdio_transport_context():
        mcp.run()


if __name__ == "__main__":
    main()
