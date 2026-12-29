import asyncio
from typing import Annotated

from pydantic import BeforeValidator

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.deps import get_trading_service
from app.services.products.capabilities import contract_capabilities
from app.core.instrument_types import InstrumentType
from app.core.security import (
    DIAGNOSTICS_SCOPE,
    EXECUTE_SCOPE,
    PREVIEW_SCOPE,
    READ_SCOPE,
    require_http_scopes,
)
from app.models.trading import (
    AccountSummaryResponse,
    AccountRiskSnapshotResponse,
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
    PnLSubscriptionsResponse,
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
    InstrumentContractSpec,
    LevelMapResponse,
    MarketSnapshotResponse,
    MarketSessionStatusResponse,
    MarketQuoteResponse,
    MultiTimeframeBarsResponse,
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
    PositionExitOcaRequest,
    OcaPairApprovalRequest,
    OcaPairRiskPreviewResponse,
    PositionActionPlanResponse,
    PositionSnapshotResponse,
    PositionResponse,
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

router = APIRouter(prefix="/trading", tags=["trading"])


@router.get('/execution-guard', response_model=ExecutionGuardStatus)
async def get_execution_guard(_: object = Depends(require_http_scopes(DIAGNOSTICS_SCOPE))) -> ExecutionGuardStatus:
    return ExecutionGuardStatus(**execution_guard.status())


@router.post('/execution-guard/recover-pre-effect', response_model=ExecutionGuardStatus)
async def recover_pre_effect_guard(request: PreEffectGuardRecoveryRequest,
                                   _: object = Depends(require_http_scopes(EXECUTE_SCOPE))) -> ExecutionGuardStatus:
    execution_guard.recover_pre_effect(request.guard_id, request.actor)
    return ExecutionGuardStatus(**execution_guard.status())


async def _with_market_data_timeout(coro, *, seconds: float):
    try:
        return await asyncio.wait_for(coro, timeout=seconds)
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Timed out waiting for market data from IB Gateway",
        ) from exc


@router.post("/connect", response_model=dict[str, str])
async def connect(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(DIAGNOSTICS_SCOPE)),
) -> dict[str, str]:
    await trading_service.ensure_connected()
    return {"status": "connected"}


@router.get("/probe", response_model=ConnectivityProbeResponse)
async def probe(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(DIAGNOSTICS_SCOPE)),
) -> ConnectivityProbeResponse:
    return await trading_service.probe()


@router.post("/disconnect", response_model=dict[str, str])
async def disconnect(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(DIAGNOSTICS_SCOPE)),
) -> dict[str, str]:
    await trading_service.disconnect()
    return {"status": "disconnected"}


@router.get("/account", response_model=AccountSummaryResponse)
async def account_summary(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> AccountSummaryResponse:
    return await trading_service.get_account_summary()


@router.get('/pnl/subscriptions', response_model=PnLSubscriptionsResponse)
async def pnl_subscriptions(trading_service: TradingService = Depends(get_trading_service),
                            _: object = Depends(require_http_scopes(READ_SCOPE))) -> PnLSubscriptionsResponse:
    return await trading_service.get_pnl_subscriptions()


@router.post('/pnl/subscriptions/cancel', response_model=CancelPnLSubscriptionResponse)
async def cancel_pnl_subscription(request: CancelPnLSubscriptionRequest,
                                  trading_service: TradingService = Depends(get_trading_service),
                                  _: object = Depends(require_http_scopes(PREVIEW_SCOPE))) -> CancelPnLSubscriptionResponse:
    return await trading_service.cancel_pnl_subscription(request)


@router.get("/instruments/supported", response_model=SupportedInstrumentTypesResponse)
async def supported_instrument_types(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> SupportedInstrumentTypesResponse:
    return await trading_service.get_supported_instrument_types()


@router.post("/contracts/discover", response_model=ContractDiscoveryResponse)
async def discover_contracts(
    query: ContractDiscoveryRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> ContractDiscoveryResponse:
    return await trading_service.discover_contracts(query)


@router.get("/contracts/market-rules/{market_rule_id}", response_model=MarketRuleResponse)
async def market_rule(market_rule_id: int, trading_service: TradingService = Depends(get_trading_service),
                      _: object = Depends(require_http_scopes(READ_SCOPE))) -> MarketRuleResponse:
    return await trading_service.get_market_rule(market_rule_id)


@router.post("/contracts/market-rules/resolve", response_model=ContractVenueMarketRuleResponse)
async def resolve_contract_venue_market_rule(query: ContractVenueMarketRuleRequest,
                                             trading_service: TradingService = Depends(get_trading_service),
                                             _: object = Depends(require_http_scopes(READ_SCOPE))) -> ContractVenueMarketRuleResponse:
    return await trading_service.resolve_contract_venue_market_rule(query)


@router.get("/contracts/market-depth-venues", response_model=MarketDepthVenuesResponse)
async def market_depth_venues(
    limit: int = Query(default=100, ge=1, le=500),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> MarketDepthVenuesResponse:
    return await trading_service.get_market_depth_venues(limit)


@router.post("/contracts/quote", response_model=GenericContractQuoteResponse)
async def generic_contract_quote(
    query: GenericContractQuoteRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> GenericContractQuoteResponse:
    return await _with_market_data_timeout(
        trading_service.get_generic_contract_quote(query),
        seconds=trading_service.quote_total_timeout_seconds,
    )


@router.post('/contracts/pnl', response_model=GenericContractPnLResponse)
async def generic_contract_pnl(query: GenericContractPnLRequest,
                               trading_service: TradingService = Depends(get_trading_service),
                               _: object = Depends(require_http_scopes(READ_SCOPE))) -> GenericContractPnLResponse:
    return await trading_service.get_generic_contract_pnl(query)


@router.post("/contracts/combo-quote", response_model=ComboQuoteResponse)
async def combo_contract_quote(
    query: ComboQuoteRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> ComboQuoteResponse:
    return await _with_market_data_timeout(
        trading_service.get_combo_quote(query),
        seconds=trading_service.combo_quote_total_timeout_seconds(len(query.legs)),
    )


@router.post("/contracts/combo-leg-history", response_model=ComboLegHistoryResponse)
async def combo_leg_history(
    query: ComboHistoryRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> ComboLegHistoryResponse:
    return await _with_market_data_timeout(
        trading_service.get_combo_leg_history(query),
        seconds=trading_service.historical_total_timeout_seconds(len(query.legs)),
    )


@router.post("/contracts/history", response_model=GenericHistoryResponse)
async def generic_contract_history(
    query: GenericHistoryRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> GenericHistoryResponse:
    return await _with_market_data_timeout(
        trading_service.get_generic_history(query),
        seconds=trading_service.historical_request_timeout_seconds,
    )

@router.post("/contracts/option-chains", response_model=OptionChainsResponse)
async def option_chains(
    query: OptionChainRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> OptionChainsResponse:
    return await trading_service.get_option_chains(query)


@router.get("/contracts/portfolio", response_model=GenericPortfolioResponse)
async def generic_portfolio(account: str | None = None, trading_service: TradingService = Depends(get_trading_service),
                            _: object = Depends(require_http_scopes(READ_SCOPE))) -> GenericPortfolioResponse:
    return await trading_service.get_generic_portfolio(account)


@router.get("/contracts/open-orders", response_model=GenericOpenOrdersResponse)
async def generic_open_orders(account: str | None = None, trading_service: TradingService = Depends(get_trading_service),
                              _: object = Depends(require_http_scopes(READ_SCOPE))) -> GenericOpenOrdersResponse:
    return await trading_service.get_generic_open_orders(account)


@router.post("/contracts/paper-margin-preview", response_model=PaperMarginPreviewResponse,
             description="Opt-in Paper-only broker what-if; not an order or risk approval.")
async def paper_margin_preview(
    query: PaperMarginPreviewRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> PaperMarginPreviewResponse:
    return await trading_service.paper_margin_preview(query)


@router.get("/contracts/capabilities", response_model=ContractCapabilitiesResponse)
async def generic_contract_capabilities(
    sec_type: str | None = Query(default=None, min_length=1, max_length=24, pattern=r"^[A-Za-z+]+$"),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> ContractCapabilitiesResponse:
    return contract_capabilities(sec_type)


@router.post("/contracts/combo-history", response_model=ComboHistoryResponse)
async def combo_contract_history(query: ComboHistoryRequest, trading_service: TradingService = Depends(get_trading_service),
                                 _: object = Depends(require_http_scopes(READ_SCOPE))) -> ComboHistoryResponse:
    return await _with_market_data_timeout(
        trading_service.get_combo_history(query),
        seconds=trading_service.historical_total_timeout_seconds(len(query.legs) + 1),
    )


@router.post("/contracts/stock-symbol-search", response_model=StockSymbolSearchResponse)
async def stock_symbol_search(query: StockSymbolSearchRequest, trading_service: TradingService = Depends(get_trading_service),
                              _: object = Depends(require_http_scopes(READ_SCOPE))) -> StockSymbolSearchResponse:
    return await trading_service.search_stock_symbols(query)


@router.get("/account/risk", response_model=AccountRiskSnapshotResponse)
async def account_risk_snapshot(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> AccountRiskSnapshotResponse:
    return await trading_service.get_account_risk_snapshot()


@router.get("/account/risk/portfolio", response_model=PortfolioRiskSnapshotResponse)
async def portfolio_risk_snapshot(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> PortfolioRiskSnapshotResponse:
    return await trading_service.get_portfolio_risk_snapshot()


@router.get("/positions", response_model=list[PositionResponse])
async def positions(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> list[PositionResponse]:
    return await trading_service.get_positions()


@router.get("/orders/open", response_model=list[OpenOrderResponse])
async def open_orders(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> list[OpenOrderResponse]:
    return await trading_service.get_open_orders()


@router.get("/orders/executions", response_model=list[ExecutionReportResponse],
            description="Account-scoped cached fills only; an empty result does not establish complete broker history or final order status.")
async def executions(
    account: str | None = Query(default=None, min_length=1, max_length=64),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> list[ExecutionReportResponse]:
    return await trading_service.get_recent_executions(requested_account=account)


@router.get("/orders/executions/broker-snapshot", response_model=BrokerExecutionSnapshot,
            description="Request account-scoped broker executions; history and visibility can be incomplete.")
async def broker_execution_snapshot(
    account: str | None = Query(default=None, min_length=1, max_length=64),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> BrokerExecutionSnapshot:
    return await trading_service.get_broker_execution_snapshot(requested_account=account)


@router.get("/risk/daily-exposure", response_model=DailyExposureReadResponse)
async def daily_exposure(
    account: str | None = Query(default=None, min_length=1, max_length=64),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> DailyExposureReadResponse:
    return await trading_service.get_daily_exposure_read(requested_account=account)


@router.get("/orders/executions/ledger-comparison", response_model=BrokerLedgerComparisonResponse,
            description="Compare one bounded broker observation with local stock execution evidence; never reconciles or authorizes trading.")
async def broker_ledger_comparison(
    account: str | None = Query(default=None, min_length=1, max_length=64),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> BrokerLedgerComparisonResponse:
    return await trading_service.get_broker_ledger_comparison(requested_account=account)


@router.get("/orders/history/legacy-missing-audit", response_model=LegacyMissingAuditResponse)
async def legacy_missing_audit(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> LegacyMissingAuditResponse:
    return await trading_service.get_legacy_missing_audit()


@router.get("/orders/history/legacy-fill-audit", response_model=LegacyFillAuditResponse)
async def legacy_fill_audit(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> LegacyFillAuditResponse:
    return await trading_service.get_legacy_fill_audit()


@router.get("/orders/history", response_model=list[OrderLifecycleEventResponse])
async def order_history(
    limit: int = Query(default=50, ge=1, le=200),
    symbol: str | None = Query(default=None),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> list[OrderLifecycleEventResponse]:
    return await trading_service.get_order_history(limit=limit, symbol=symbol)


@router.get("/positions/history", response_model=list[PositionSnapshotResponse])
async def position_history(
    limit: int = Query(default=50, ge=1, le=200),
    symbol: str | None = Query(default=None),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> list[PositionSnapshotResponse]:
    return await trading_service.get_position_history(limit=limit, symbol=symbol)


@router.get("/orders/audit", response_model=list[AuditEventResponse])
async def audit_events(
    limit: int = Query(default=50, ge=1, le=200),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> list[AuditEventResponse]:
    return await trading_service.get_recent_audit_events(limit=limit)


@router.get("/orders/audit/summary", response_model=AuditBehaviorSummaryResponse)
async def audit_summary(
    limit: int = Query(default=500, ge=1, le=2000),
    breakdown_by: str | None = Query(default=None, pattern="^(agent_id|run_id|strategy_id|request_source)$"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> AuditBehaviorSummaryResponse:
    return await trading_service.get_audit_behavior_summary(limit=limit, breakdown_by=breakdown_by)


@router.get("/orders/status/{order_id}", response_model=OrderStatusResponse)
async def order_status(
    order_id: str,
    account: str | None = Query(default=None, min_length=1, max_length=64),
    client_id: int | None = Query(default=None, ge=0),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> OrderStatusResponse:
    return await trading_service.get_order_status(order_id, requested_account=account, client_id=client_id)


@router.get("/orders/execution-quality/{order_id}", response_model=ExecutionQualityResponse)
async def execution_quality(
    order_id: str,
    account: str | None = Query(default=None, min_length=1, max_length=64),
    client_id: int | None = Query(default=None, ge=0),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> ExecutionQualityResponse:
    return await trading_service.get_execution_quality(order_id, requested_account=account, client_id=client_id)


@router.get("/contracts/stock/{symbol}", response_model=QualifiedStockContractResponse)
async def qualify_stock_contract(
    symbol: str,
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> QualifiedStockContractResponse:
    return await trading_service.qualify_symbol(
        symbol=symbol,
        exchange=exchange,
        currency=currency,
        primary_exchange=primary_exchange,
    )


@router.get("/contracts/{instrument_type}/{symbol}", response_model=QualifiedContractResponse)
async def qualify_contract(
    instrument_type: InstrumentType,
    symbol: str,
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> QualifiedContractResponse:
    return await trading_service.qualify_instrument(
        InstrumentContractSpec(
            instrument_type=instrument_type,
            symbol=symbol,
            exchange=exchange,
            currency=currency,
            primary_exchange=primary_exchange,
        )
    )


@router.get("/quote/{symbol}", response_model=MarketQuoteResponse)
async def quote(
    symbol: str,
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> MarketQuoteResponse:
    return await _with_market_data_timeout(
        trading_service.get_stock_quote(
            symbol=symbol,
            exchange=exchange,
            currency=currency,
            primary_exchange=primary_exchange,
        ),
        seconds=trading_service.quote_total_timeout_seconds,
    )


@router.get("/quote/{instrument_type}/{symbol}", response_model=MarketQuoteResponse)
async def instrument_quote(
    instrument_type: InstrumentType,
    symbol: str,
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> MarketQuoteResponse:
    return await _with_market_data_timeout(
        trading_service.get_market_quote(
            InstrumentContractSpec(
                instrument_type=instrument_type,
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            )
        ),
        seconds=trading_service.quote_total_timeout_seconds,
    )


@router.get("/market-snapshot/{symbol}", response_model=MarketSnapshotResponse)
async def market_snapshot(
    symbol: str,
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> MarketSnapshotResponse:
    return await _with_market_data_timeout(
        trading_service.get_market_snapshot(
            symbol=symbol,
            exchange=exchange,
            currency=currency,
            primary_exchange=primary_exchange,
        ),
        seconds=trading_service.quote_total_timeout_seconds,
    )


@router.get("/market-snapshot/{instrument_type}/{symbol}", response_model=MarketSnapshotResponse)
async def instrument_market_snapshot(
    instrument_type: InstrumentType,
    symbol: str,
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> MarketSnapshotResponse:
    return await _with_market_data_timeout(
        trading_service.get_instrument_snapshot(
            InstrumentContractSpec(
                instrument_type=instrument_type,
                symbol=symbol,
                exchange=exchange,
                currency=currency,
                primary_exchange=primary_exchange,
            )
        ),
        seconds=trading_service.quote_total_timeout_seconds,
    )


@router.get("/bars/{instrument_type}/{symbol}", response_model=HistoricalBarsResponse)
async def historical_bars(
    instrument_type: InstrumentType,
    symbol: str,
    timeframe: str = Query(default="5 mins"),
    duration: str = Query(default="1 D"),
    what_to_show: str = Query(default="TRADES"),
    use_rth: bool = Query(default=True),
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> HistoricalBarsResponse:
    return await _with_market_data_timeout(
        trading_service.get_historical_bars(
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
        seconds=trading_service.historical_total_timeout_seconds(1),
    )


@router.get("/bars/{instrument_type}/{symbol}/multi-timeframe", response_model=MultiTimeframeBarsResponse)
async def multi_timeframe_bars(
    instrument_type: InstrumentType,
    symbol: str,
    what_to_show: str = Query(default="TRADES"),
    use_rth: bool = Query(default=True),
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> MultiTimeframeBarsResponse:
    return await _with_market_data_timeout(
        trading_service.get_multi_timeframe_bars(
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
        seconds=trading_service.historical_total_timeout_seconds(4),
    )


@router.get("/levels/{instrument_type}/{symbol}", response_model=LevelMapResponse)
async def level_map(
    instrument_type: InstrumentType,
    symbol: str,
    intraday_timeframe: str = Query(default="5 mins"),
    intraday_duration: str = Query(default="1 D"),
    daily_duration: str = Query(default="10 D"),
    what_to_show: str = Query(default="TRADES"),
    use_rth: bool = Query(default=True),
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> LevelMapResponse:
    return await _with_market_data_timeout(
        trading_service.get_level_map(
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
        seconds=trading_service.historical_total_timeout_seconds(2),
    )


def _contract_id_query_input(value):
    # Query parameters arrive as text; reject floats, booleans and non-ASCII
    # numerals before Pydantic performs integer conversion.
    if isinstance(value, str) and (not value.isascii() or not value.isdecimal()):
        raise ValueError("Contract ID must be an unsigned decimal integer")
    return value


@router.get("/market-session", response_model=MarketSessionStatusResponse)
async def market_session(
    con_id: Annotated[int | None, BeforeValidator(_contract_id_query_input), Query(gt=0, lt=2147483647)] = None,
    exchange: str | None = Query(default=None, min_length=1, max_length=64),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> MarketSessionStatusResponse:
    return await trading_service.get_market_session_status(con_id=con_id, exchange=exchange)


@router.get("/exposure/{symbol}", response_model=SymbolExposureResponse)
async def symbol_exposure(
    symbol: str,
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> SymbolExposureResponse:
    return await trading_service.get_symbol_exposure(
        instrument_type="stock",
        symbol=symbol,
        exchange=exchange,
        currency=currency,
        primary_exchange=primary_exchange,
    )


@router.get("/exposure/{instrument_type}/{symbol}", response_model=SymbolExposureResponse)
async def instrument_symbol_exposure(
    instrument_type: InstrumentType,
    symbol: str,
    primary_exchange: str | None = Query(default=None),
    currency: str = Query(default="USD"),
    exchange: str = Query(default="SMART"),
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> SymbolExposureResponse:
    return await trading_service.get_symbol_exposure(
        instrument_type=instrument_type,
        symbol=symbol,
        exchange=exchange,
        currency=currency,
        primary_exchange=primary_exchange,
    )


@router.post("/orders/conflicts", response_model=SymbolConflictResponse)
async def order_conflicts(
    request: OrderPreviewRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> SymbolConflictResponse:
    return await trading_service.get_order_conflicts(
        instrument_type=request.instrument_type,
        symbol=request.symbol,
        action=request.action,
        quantity=request.quantity,
        exchange=request.exchange,
        currency=request.currency,
        primary_exchange=request.primary_exchange,
    )


@router.post("/orders/cash-sizing", response_model=CashSizingResponse)
async def cash_sizing(
    request: CashSizingRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> CashSizingResponse:
    return await trading_service.get_cash_sizing(request)


@router.post("/orders/guardrails", response_model=ExecutionGuardrailsResponse)
async def execution_guardrails(
    request: OrderPreviewRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> ExecutionGuardrailsResponse:
    return await trading_service.get_execution_guardrails(request)


@router.get("/policy/profile", response_model=PolicyProfileResponse)
async def policy_profile(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(READ_SCOPE)),
) -> PolicyProfileResponse:
    return await trading_service.get_policy_profile()


@router.post("/orders/advice", response_model=OrderAdvisorResponse)
async def order_advice(
    request: OrderPreviewRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> OrderAdvisorResponse:
    return await trading_service.advise_order(request)


@router.post("/orders/evaluate", response_model=TradeCandidateEvaluationResponse)
async def evaluate_trade_candidate(
    request: OrderPreviewRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> TradeCandidateEvaluationResponse:
    return await trading_service.evaluate_trade_candidate(request)


@router.post("/orders/preview", response_model=OrderPreviewResponse)
async def preview_order(
    request: OrderPreviewRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> OrderPreviewResponse:
    return await trading_service.preview_order(request)


@router.post("/positions/open/preview", response_model=PositionActionPlanResponse)
async def preview_open_position(
    request: OpenPositionRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> PositionActionPlanResponse:
    return await trading_service.preview_open_position(request)


@router.post("/positions/open", response_model=OrderSubmissionResponse)
async def submit_open_position(
    request: OpenPositionRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> OrderSubmissionResponse:
    return await trading_service.submit_open_position(request)


@router.post("/positions/reduce/preview", response_model=PositionActionPlanResponse)
async def preview_reduce_position(
    request: ReducePositionRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> PositionActionPlanResponse:
    return await trading_service.preview_reduce_position(request)


@router.post("/positions/reduce", response_model=OrderSubmissionResponse)
async def submit_reduce_position(
    request: ReducePositionRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> OrderSubmissionResponse:
    return await trading_service.submit_reduce_position(request)


@router.post("/positions/exit/oca/preview", response_model=OcaPairRiskPreviewResponse)
async def preview_position_exit_oca(
    request: PositionExitOcaRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> OcaPairRiskPreviewResponse:
    return await trading_service.preview_position_exit_oca(request)


@router.post("/positions/exit/oca/approval-mandate", response_model=ApprovalMandateResponse)
async def create_oca_pair_approval_mandate(
    request: OcaPairApprovalRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> ApprovalMandateResponse:
    return await trading_service.create_oca_pair_approval_mandate(request)


@router.post("/positions/exit/oca", response_model=OrderSubmissionResponse)
async def submit_position_exit_oca(
    request: PositionExitOcaRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> OrderSubmissionResponse:
    return await trading_service.submit_position_exit_oca(request)


@router.post("/orders/submit", response_model=OrderSubmissionResponse)
async def submit_order(
    request: OrderPreviewRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> OrderSubmissionResponse:
    return await trading_service.submit_order(request)


@router.post("/orders/approval-mandate", response_model=ApprovalMandateResponse)
async def create_approval_mandate(
    request: ApprovalMandateRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> ApprovalMandateResponse:
    return await trading_service.create_approval_mandate(request)


@router.get("/orders/approval-mandate/{mandate_id}", response_model=ApprovalMandateResponse)
async def get_approval_mandate(
    mandate_id: str,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> ApprovalMandateResponse:
    return await trading_service.get_approval_mandate(mandate_id)


@router.post("/orders/approval-mandate/{mandate_id}/approve", response_model=ApprovalMandateResponse)
async def approve_approval_mandate(
    mandate_id: str,
    request: ApprovalDecisionRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> ApprovalMandateResponse:
    return await trading_service.approve_mandate(mandate_id, request)


@router.post("/orders/approval-mandate/{mandate_id}/reject", response_model=ApprovalMandateResponse)
async def reject_approval_mandate(
    mandate_id: str,
    request: ApprovalDecisionRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> ApprovalMandateResponse:
    return await trading_service.reject_mandate(mandate_id, request)


@router.post("/orders/approval-mandate/{mandate_id}/revoke", response_model=ApprovalMandateResponse)
async def revoke_approval_mandate(
    mandate_id: str,
    request: ApprovalDecisionRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> ApprovalMandateResponse:
    return await trading_service.revoke_mandate(mandate_id, request)


@router.post("/orders/cancel/{order_id}", response_model=OrderCancellationResponse)
async def cancel_order(
    order_id: str,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> OrderCancellationResponse:
    return await trading_service.cancel_order(order_id)


@router.post("/orders/cancel-all", response_model=CancelAllOrdersResponse)
async def cancel_all_orders(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> CancelAllOrdersResponse:
    return await trading_service.cancel_all_open_orders()


@router.post("/orders/flatten-all", response_model=list[OrderSubmissionResponse])
async def flatten_all_positions(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> list[OrderSubmissionResponse]:
    return await trading_service.flatten_all_positions()


@router.post("/orders/close-position", response_model=OrderSubmissionResponse)
async def close_position(
    request: ClosePositionRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> OrderSubmissionResponse:
    return await trading_service.close_symbol_position(request)


@router.post("/orders/replace/preview", response_model=ReplacementObservation)
async def preview_replacement(
    request: OrderReplaceRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(PREVIEW_SCOPE)),
) -> ReplacementObservation:
    return await trading_service.preview_replacement(request)


@router.post("/orders/replace", response_model=OrderSubmissionResponse)
async def replace_order(
    request: OrderReplaceRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> OrderSubmissionResponse:
    return await trading_service.replace_order(request)


@router.post("/orders/submit-market", response_model=OrderSubmissionResponse)
async def submit_market_order_compat(
    request: OrderPreviewRequest,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(EXECUTE_SCOPE)),
) -> OrderSubmissionResponse:
    market_request = request.model_copy(update={"order_type": "MKT"})
    return await trading_service.submit_order(market_request)


@router.get("/broker/reconcile", response_model=BrokerReconciliationResponse)
async def reconcile_broker(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(DIAGNOSTICS_SCOPE)),
) -> BrokerReconciliationResponse:
    return await trading_service.reconcile_broker_state()


@router.get("/broker/unresolved-submissions", response_model=UnresolvedSubmissionIntentsResponse)
async def unresolved_submissions(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(DIAGNOSTICS_SCOPE)),
) -> UnresolvedSubmissionIntentsResponse:
    return submission_journal.unresolved()


@router.get("/broker/unresolved-submissions/{request_id}/observations", response_model=SubmissionBrokerObservation)
async def observe_unresolved_submission(
    request_id: str,
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(DIAGNOSTICS_SCOPE)),
) -> SubmissionBrokerObservation:
    return await trading_service.observe_unresolved_submission(request_id)
