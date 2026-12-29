from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.event_contracts import canonical_event_sec_type
from app.core.instrument_types import InstrumentType, ensure_supported_instrument_type


class InstrumentTypeAwareModel(BaseModel):
    @field_validator("instrument_type", check_fields=False)
    @classmethod
    def validate_instrument_type(cls, value: str | InstrumentType | None) -> InstrumentType | None:
        if value is None:
            return None
        return ensure_supported_instrument_type(value)

    @model_validator(mode="after")
    def normalize_contract_defaults(self):
        instrument_type = getattr(self, "instrument_type", None)
        exchange = getattr(self, "exchange", None)
        primary_exchange = getattr(self, "primary_exchange", None)
        currency = getattr(self, "currency", None)

        if instrument_type == InstrumentType.FOREX:
            if isinstance(exchange, str) and exchange.strip().upper() in {"", "SMART"}:
                self.exchange = "IDEALPRO"
            if primary_exchange == "":
                self.primary_exchange = None
            if isinstance(currency, str):
                self.currency = currency.strip().upper()
        return self


class InstrumentContractSpec(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = Field(default=InstrumentType.STOCK)
    symbol: str
    exchange: str = "SMART"
    currency: str = "USD"
    primary_exchange: str | None = None


class ContractComboLeg(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    con_id: int = Field(strict=True, gt=0, lt=2147483647)
    ratio: int = Field(gt=0)
    action: str = Field(pattern=r"^(BUY|SELL)$")
    exchange: str = Field(min_length=1, max_length=64)
    open_close: int = Field(default=0, ge=0, le=3)
    short_sale_slot: int = Field(default=0, ge=0, le=2)
    designated_location: str = Field(default="", max_length=128)
    exempt_code: int = -1


class DeltaNeutralFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    con_id: int = Field(strict=True, gt=0, lt=2147483647)
    delta: float = Field(allow_inf_nan=False)
    price: float = Field(allow_inf_nan=False)


class SecurityIdentifier(BaseModel):
    type: str
    value: str


class BondContractDetails(BaseModel):
    cusip: str | None = None
    ratings: str | None = None
    description_appendix: str | None = None
    bond_type: str | None = None
    coupon_type: str | None = None
    coupon: float | None = None
    maturity: str | None = None
    issue_date: str | None = None
    callable_reported: bool | None = None
    putable_reported: bool | None = None
    convertible_reported: bool | None = None
    next_option_date: str | None = None
    next_option_type: str | None = None
    next_option_partial_reported: bool | None = None
    notes: str | None = None
    notice: str = ("IBKR may omit these fields. False/default flags and zero coupon are reported as unknown, "
                   "not proof of absence; availability depends on broker data and entitlements.")


class ContractDiscoveryRequest(BaseModel):
    """Broker contract lookup; discovery does not grant trading support."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    sec_type: str = Field(default="", max_length=24, pattern=r"^[A-Za-z+]*$")
    con_id: int = Field(default=0, strict=True, ge=0, lt=2147483647)
    symbol: str = Field(default="", max_length=64)
    exchange: str = Field(default="", max_length=64)
    currency: str = Field(default="", max_length=12)
    primary_exchange: str = Field(default="", max_length=64)
    local_symbol: str = Field(default="", max_length=128)
    trading_class: str = Field(default="", max_length=64)
    expiry: str = Field(default="", max_length=8, pattern=r"^([0-9]{6}|[0-9]{8})?$")
    last_trade_date: str = Field(default="", max_length=8, pattern=r"^([0-9]{8})?$")
    strike: float = Field(default=0, allow_inf_nan=False)
    right: str = Field(default="", max_length=4)
    multiplier: str = Field(default="", max_length=24)
    sec_id_type: str = Field(default="", max_length=16)
    sec_id: str = Field(default="", max_length=64)
    description: str = Field(default="", max_length=256)
    issuer_id: str = Field(default="", max_length=64)
    include_expired: bool = False
    combo_legs_description: str = Field(default="", max_length=1024)
    combo_legs: list[ContractComboLeg] = Field(default_factory=list, max_length=100)
    delta_neutral: DeltaNeutralFields | None = None
    limit: int = Field(default=25, ge=1, le=100)

    @model_validator(mode="after")
    def require_specific_identity(self):
        sec_type = self.sec_type.upper()
        if sec_type in {"EVENT", "EC"}:
            event_tws_type = canonical_event_sec_type(sec_type, self.exchange)
            if event_tws_type is None:
                venues = "FORECASTX, KALSHI, CME, CBOT, COMEX, or NYMEX" if sec_type == "EVENT" else "a CME venue"
                raise ValueError(f"{sec_type} discovery requires a supported event-contract exchange ({venues})")
            if sec_type == "EC" and self.trading_class and not self.trading_class.upper().startswith("EC"):
                raise ValueError("EC discovery trading_class must use IBKR's EC prefix")
            if event_tws_type == "FOP" and not (
                self.con_id or self.local_symbol or self.sec_id or self.trading_class.upper().startswith("EC")
            ):
                raise ValueError("CME event discovery requires con_id, local_symbol, sec_id or an EC-prefixed trading_class")
        if bool(self.sec_id_type) != bool(self.sec_id):
            raise ValueError("sec_id_type and sec_id must be supplied together")
        news_provider_lookup = self.sec_type.upper() == "NEWS" and bool(self.exchange)
        if not (self.con_id or (self.sec_id_type and self.sec_id) or news_provider_lookup or
                (self.sec_type and (self.symbol or self.local_symbol)) or
                (self.sec_type.upper() == "BAG" and self.combo_legs and self.exchange)):
            raise ValueError("Provide con_id, a security identifier, or sec_type with symbol/local_symbol")
        # IBKR warns that incomplete IOPT lookups can return thousands of
        # instruments and disconnect TWS; a client-side result limit is too late.
        if self.sec_type.upper() == "IOPT" and not (self.con_id or self.local_symbol):
            raise ValueError("IOPT discovery requires con_id or local_symbol")
        effective_sec_type = canonical_event_sec_type(sec_type, self.exchange) or sec_type
        event_class_identity = (
            sec_type in {"EVENT", "EC"} and effective_sec_type == "FOP"
            and self.symbol and self.trading_class.upper().startswith("EC")
        )
        if (effective_sec_type in {"OPT", "FOP", "WAR", "IOPT"} and not
                (self.con_id or self.local_symbol or self.expiry or self.sec_id or event_class_identity)):
            raise ValueError("Derivative discovery requires expiry, con_id, local_symbol or security identifier")
        if self.combo_legs and self.sec_type.upper() != "BAG":
            raise ValueError("Combo legs require sec_type BAG")
        if self.delta_neutral is not None and self.sec_type.upper() != "BAG":
            raise ValueError("Delta-neutral fields require sec_type BAG")
        return self

    @property
    def tws_sec_type(self) -> str:
        """The canonical TWS type used for this request, preserving aliases on the input."""
        return canonical_event_sec_type(self.sec_type, self.exchange) or self.sec_type.upper()


class VenueMarketRule(BaseModel):
    exchange: str
    market_rule_id: int | None


class DiscoveredContract(BaseModel):
    con_id: int
    sec_type: str
    symbol: str
    exchange: str
    primary_exchange: str
    currency: str
    local_symbol: str
    trading_class: str
    expiry: str
    last_trade_date: str = ""
    strike: float
    right: str
    multiplier: str
    sec_id_type: str = ""
    sec_id: str = ""
    description: str = ""
    issuer_id: str = ""
    combo_legs_description: str = ""
    delta_neutral: DeltaNeutralFields | None = None
    combo_legs: list[ContractComboLeg] = Field(default_factory=list)
    long_name: str
    min_tick: float | None
    min_size: float | None
    size_increment: float | None
    order_types: str
    valid_exchanges: str
    market_rule_ids: str
    venue_market_rules: list[VenueMarketRule] = Field(default_factory=list)
    venue_rule_warning: str | None = None
    time_zone: str
    trading_hours: str
    liquid_hours: str
    underlying_con_id: int
    underlying_symbol: str = ""
    underlying_sec_type: str = ""
    contract_month: str = ""
    real_expiration_date: str = ""
    last_trade_time: str = ""
    market_name: str = ""
    industry: str = ""
    category: str = ""
    subcategory: str = ""
    stock_type: str = ""
    md_size_multiplier: int | None = None
    agg_group: int | None = None
    price_magnifier: int | None = None
    suggested_size_increment: float | None = None
    economic_value_rule: str = ""
    economic_value_multiplier: float | None = None
    security_identifiers: list[SecurityIdentifier] = Field(default_factory=list)
    bond: BondContractDetails | None = None
    min_algo_size: float | None = None
    last_price_precision: int | None = None
    last_size_precision: int | None = None
    fund_name: str = ""
    fund_family: str = ""
    fund_type: str = ""
    fund_front_load: str = ""
    fund_back_load: str = ""
    fund_back_load_time_interval: str = ""
    fund_management_fee: str = ""
    fund_closed: bool = False
    fund_closed_for_new_investors: bool = False
    fund_closed_for_new_money: bool = False
    fund_notify_amount: str = ""
    fund_minimum_initial_purchase: str = ""
    fund_subsequent_minimum_purchase: str = ""
    fund_blue_sky_states: str = ""
    fund_blue_sky_territories: str = ""
    fund_distribution_policy_indicator: str = ""
    fund_asset_type: str = ""
    ineligibility_reasons: list[str] = Field(default_factory=list)
    event_contract_id: str = ""
    event_contract_description: str = ""
    event_contract_description_secondary: str = ""
    settlement_method: str = ""
    metadata_warnings: list[str] = Field(default_factory=list)
    include_expired: bool = False


class ContractDiscoveryResponse(BaseModel):
    results: list[DiscoveredContract]
    returned_count: int
    total_matches: int
    truncated: bool
    notice: str = ("Discovery only; returned contracts are not necessarily supported for trading or market data. "
                   "The result limit does not limit the upstream broker response.")


class PriceIncrementItem(BaseModel):
    low_edge: float
    increment: float


class MarketRuleResponse(BaseModel):
    market_rule_id: int
    available: bool
    increments: list[PriceIncrementItem]
    observed_at: datetime
    from_cache: bool
    notice: str = ("A rule can be cached for this client session and may change. Use the intended exchange; "
                   "this observation does not validate an order or confer trading permission.")


class ContractVenueMarketRuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    con_id: int = Field(strict=True, gt=0, lt=2147483647)
    exchange: str = Field(min_length=1, max_length=64)
    reference_price: Decimal | None = Field(default=None, allow_inf_nan=False,
                                             gt=Decimal("-1e100"), lt=Decimal("1e100"))

    reference_quantity: Decimal | None = Field(default=None, gt=0, lt=Decimal("1e100"), allow_inf_nan=False)

    @field_validator("reference_price", "reference_quantity", mode="before")
    @classmethod
    def reject_boolean_price(cls, value):
        if isinstance(value, bool) or (isinstance(value, str) and len(value) > 128):
            raise ValueError("Reference price must be a bounded finite number")
        return value

    @field_validator("exchange")
    @classmethod
    def validate_exchange(cls, value: str) -> str:
        if not value.isascii() or not value.isprintable() or any(char.isspace() for char in value):
            raise ValueError("Exchange must be an explicit printable ASCII venue without whitespace")
        return value.upper()


class ContractVenueMarketRuleResponse(BaseModel):
    con_id: int
    sec_type: str
    symbol: str
    currency: str
    exchange: str
    market_rule_id: int | None = None
    status: Literal["available", "venue_unavailable", "rule_unavailable", "bands_unavailable"]
    increments: list[PriceIncrementItem] = Field(default_factory=list)
    reference_price: Decimal | None = None
    band_selection: Literal["not_requested", "selected", "below_first_band", "unavailable"] = "not_requested"
    selected_band: PriceIncrementItem | None = None
    reference_price_on_grid: bool | None = None
    min_size: Decimal | None = None
    size_increment: Decimal | None = None
    reference_quantity: Decimal | None = None
    quantity_meets_minimum: bool | None = None
    reference_quantity_on_grid: bool | None = None
    observed_at: datetime | None = None
    from_cache: bool | None = None
    authorizes_execution: Literal[False] = False
    notice: str = ("Broker mapping and bands are informational, may be cached or change, and do not "
                   "validate a price or authorize an order.")


class StockSymbolSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    pattern: str = Field(min_length=1, max_length=64)
    limit: int = Field(default=16, ge=1, le=16)

    @field_validator("pattern")
    @classmethod
    def printable_pattern(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("Search pattern must contain printable characters")
        return value


class StockSymbolMatch(BaseModel):
    con_id: int
    symbol: str
    sec_type: str
    primary_exchange: str
    currency: str
    description: str
    issuer_id: str
    derivative_sec_types: list[str]


class StockSymbolSearchResponse(BaseModel):
    pattern: str
    matches: list[StockSymbolMatch]
    broker_returned_count: int
    truncated_by_limit: bool
    broker_may_have_more: bool
    notice: str = ("IBKR matching-symbol search can return other security types and derivative types are hints; "
                   "qualify individual contracts before requesting data. This is not a complete securities catalog.")


class GenericContractQuoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    con_id: int = Field(strict=True, gt=0, lt=2147483647)
    exchange: str = Field(min_length=1, max_length=64)


class EventContractQuoteContext(BaseModel):
    """Documented event-contract terms; never an execution authorization."""
    issuer: Literal["FORECASTX", "CME", "UNKNOWN"]
    outcome: Literal["YES", "NO"] | None = None
    payout_at_expiry_if_in_the_money: float | None = None
    payout_currency: str | None = None
    bid_ask_semantics: Literal[
        "highest_bid_and_buy_yes_ask",
        "cme_option_style",
        "raw_broker_fields",
    ]
    order_type: Literal["LMT"] = "LMT"
    time_in_force: list[Literal["DAY", "GTC", "IOC"]] = Field(default_factory=lambda: ["DAY", "GTC", "IOC"])
    short_selling_permitted: Literal[False] = False
    sell_reduction_method: Literal["buy_opposite_contract", "reduce_existing_only", "unknown"]
    execution_enabled: Literal[False] = False
    notice: str = (
        "IBKR event-contract terms are shown for context only. Product-specific risk, broker permissions, "
        "settlement handling and execution remain unverified; this quote does not authorize an order. "
        "For ForecastEx, bid is Highest Bid and ask is Buy YES Now; these are not generic buy/sell sides."
    )


class MarketDepthVenue(BaseModel):
    exchange: str
    sec_type: str
    listing_exchange: str
    service_data_type: str
    aggregation_group: int


class MarketDepthVenuesResponse(BaseModel):
    venues: list[MarketDepthVenue]
    total_returned_by_broker: int
    truncated: bool
    notice: str = ("Broker venue catalogue only; it does not establish market-data entitlement, "
                   "contract support, order-book completeness or trading permission. "
                   "The response limit does not limit the upstream broker response.")


class ComboQuoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    symbol: str = Field(min_length=1, max_length=128)
    currency: str = Field(min_length=1, max_length=12)
    exchange: str = Field(min_length=1, max_length=64)
    legs: list[ContractComboLeg] = Field(min_length=2, max_length=8)
    preview_action: Literal["BUY", "SELL"] | None = None
    preview_quantity: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def require_complete_preview_intent(self):
        if (self.preview_action is None) != (self.preview_quantity is None):
            raise ValueError("preview_action and preview_quantity must be supplied together")
        return self


class QualifiedComboQuoteLeg(ContractComboLeg):
    """A submitted combo leg plus identity returned by IBKR contract details."""
    sec_type: str = Field(min_length=1, max_length=24)
    symbol: str = Field(max_length=128)
    currency: str = Field(max_length=12)
    local_symbol: str = Field(default="", max_length=128)
    trading_class: str = Field(default="", max_length=64)
    expiry: str = Field(default="", max_length=8)
    strike: float = Field(default=0, allow_inf_nan=False)
    right: str = Field(default="", max_length=4)
    multiplier: str = Field(default="", max_length=24)


class ComboQuoteResponse(BaseModel):
    symbol: str
    currency: str
    exchange: str
    legs: list[QualifiedComboQuoteLeg]
    data_mode: str
    bid: float | None = None
    bid_size: float | None = None
    ask: float | None = None
    ask_size: float | None = None
    quote_time: str | None = None
    quote_available: bool
    availability_note: str | None = None
    representation: Literal["broker_combo", "independent_leg_quotes"] = "broker_combo"
    leg_quotes: list["ComboLegQuoteObservation"] = Field(default_factory=list)
    fill_risk_preview: "ComboFillRiskPreview | None" = None
    notice: str = ("Broker-reported combination quote for broker-qualified legs; quote freshness, "
                   "leg entitlements and execution or risk support are not established.")


class ComboLegQuoteObservation(BaseModel):
    """Independent observation for one explicit leg; never an aggregate combo price."""
    con_id: int
    exchange: str
    data_mode: str
    bid: float | None = None
    bid_size: float | None = None
    ask: float | None = None
    ask_size: float | None = None
    quote_time: str | None = None
    quote_available: bool
    availability_note: str | None = None


class ComboFillScenarioLeg(BaseModel):
    con_id: int
    sec_type: str
    currency: str
    ratio: int
    combo_leg_action: Literal["BUY", "SELL"]
    signed_quantity: float


class ComboFillScenario(BaseModel):
    scenario: Literal["all_legs_fill", "one_leg_fills_alone", "multiple_legs_fill_subset"]
    isolated_leg_con_id: int | None = None
    filled_leg_con_ids: list[int]
    legs: list[ComboFillScenarioLeg]
    estimated_net_price: float | None = None
    estimated_price_currency: str | None = None
    estimated_common_multiplier: float | None = None


class ComboFillRiskPreview(BaseModel):
    combo_action: Literal["BUY", "SELL"]
    combo_quantity: float
    scenarios: list[ComboFillScenario]
    routing_guarantee: Literal["unverified"] = "unverified"
    authorizes_execution: Literal[False] = False
    notice: str = ("Signed leg quantities enumerate every non-empty subset of legs filling at the requested "
                   "whole-combo quantity, with each selected leg filled at its full ratio. Intermediate partial "
                   "quantities within a leg are not enumerated. When independent live leg quotes have sufficient "
                   "size, a common currency and multiplier, `estimated_net_price` sums their marketable top-of-book "
                   "sides for that subset, in the direction of the requested combo action; it is not an IBKR BAG "
                   "quote. A positive value is a debit for BUY or a credit for SELL. "
                   "The broker routing guarantee, actual partial-fill sequence, product pricing, account exposure "
                   "and margin are not verified; this preview cannot authorize execution.")


class OptionGreeks(BaseModel):
    implied_volatility: float | None = None
    delta: float | None = None
    gamma: float | None = None
    vega: float | None = None
    theta: float | None = None
    option_price: float | None = None
    underlying_price: float | None = None
    present_value_dividends: float | None = None


class OptionModelSensitivity(BaseModel):
    multiplier: float
    model_delta: float
    quote_currency: str
    premium_change_per_underlying_unit_for_one_long_contract: float
    notice: str = ("Model sensitivity only, per one long contract and one underlying price unit. "
                   "Not maximum loss, margin, account-base exposure, assignment risk, or execution approval. "
                   "Greek freshness is not established by the quote timestamp.")


class GenericContractQuoteResponse(BaseModel):
    con_id: int
    sec_type: str
    symbol: str
    currency: str
    exchange: str
    data_mode: str
    bid: float | None = None
    bid_size: float | None = None
    ask: float | None = None
    ask_size: float | None = None
    last: float | None = None
    last_size: float | None = None
    close: float | None = None
    quote_time: str | None = None
    model_greeks: OptionGreeks | None = None
    bid_greeks: OptionGreeks | None = None
    ask_greeks: OptionGreeks | None = None
    last_greeks: OptionGreeks | None = None
    model_sensitivity: OptionModelSensitivity | None = None
    event_contract: EventContractQuoteContext | None = None
    quote_available: bool
    has_two_sided_market: bool = Field(
        description=("True only when both bid and ask prices are present. This does not establish size, "
                    "freshness, entitlement, risk support, or execution permission.")
    )
    notice: str = ("May include delayed data or a prior close. Quote freshness, execution permission "
                   "and product-specific risk support are not established.")


class OptionChainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    underlying_con_id: int = Field(strict=True, gt=0, lt=2147483647)
    underlying_exchange: str = Field(min_length=1, max_length=64)
    futures_options_exchange: str = Field(default="", max_length=64)
    max_chains: int = Field(default=25, ge=1, le=100)
    max_expirations: int = Field(default=100, ge=1, le=500)
    max_strikes: int = Field(default=250, ge=1, le=1000)


class OptionChainItem(BaseModel):
    exchange: str
    underlying_con_id: int
    trading_class: str
    multiplier: str
    expirations: list[str]
    strikes: list[float]
    total_expirations: int
    total_strikes: int
    truncated: bool


class OptionChainsResponse(BaseModel):
    underlying_con_id: int
    underlying_symbol: str
    underlying_sec_type: str
    chains: list[OptionChainItem]
    total_chains: int
    truncated: bool
    notice: str = "Expirations and strikes are broker-provided sets, not a guarantee that every combination exists or is tradable. Limits do not cap the upstream broker response."


class GenericPortfolioItem(BaseModel):
    account: str
    con_id: int
    sec_type: str
    symbol: str
    currency: str
    exchange: str
    local_symbol: str
    trading_class: str
    expiry: str
    strike: float
    right: str
    multiplier: str
    combo_legs: list[ContractComboLeg] = Field(default_factory=list)
    position: float
    market_price: float | None
    market_value: float | None
    average_cost: float | None
    unrealized_pnl: float | None
    realized_pnl: float | None


class GenericPortfolioResponse(BaseModel):
    account: str
    items: list[GenericPortfolioItem]
    reconciliation_complete: bool = False
    warnings: list[str] = Field(default_factory=list)
    notice: str = "Broker portfolio cache only; completeness, valuation freshness and product trading support are not established."


class GenericOpenOrderItem(BaseModel):
    account: str | None
    con_id: int
    sec_type: str
    symbol: str
    currency: str
    exchange: str
    local_symbol: str
    trading_class: str
    expiry: str
    strike: float
    right: str
    multiplier: str
    combo_legs: list[ContractComboLeg] = Field(default_factory=list)
    order_id: int
    perm_id: int
    client_id: int
    action: str
    order_type: str
    status: str
    total_quantity: float
    filled_quantity: float | None
    remaining_quantity: float | None
    limit_price: float | None
    stop_price: float | None
    time_in_force: str
    parent_id: int
    oca_group: str


class GenericOpenOrdersResponse(BaseModel):
    account: str
    orders: list[GenericOpenOrderItem]
    warnings: list[str] = Field(default_factory=list)
    notice: str = "Only open orders visible to this broker session are reported; other sessions may have additional orders."


class ContractCapability(BaseModel):
    sec_type: str
    description: str
    discovery: Literal['conditional', 'unsupported'] = 'conditional'
    generic_quote: Literal['conditional', 'unsupported'] = 'conditional'
    generic_history: Literal['conditional', 'unsupported'] = 'conditional'
    generic_position_pnl: Literal['conditional', 'unsupported'] = 'conditional'
    portfolio_read: Literal['conditional', 'unsupported'] = 'conditional'
    open_orders_read: Literal['conditional', 'unsupported'] = 'conditional'
    explicit_combo_quote: Literal['conditional', 'unsupported'] = 'unsupported'
    explicit_combo_history: Literal['conditional', 'unsupported'] = 'unsupported'
    option_greeks: Literal['conditional', 'unsupported'] = 'unsupported'
    risk_preview: Literal['estimate_only', 'conditional', 'unsupported'] = 'unsupported'
    paper_margin_preview: Literal['conditional', 'unsupported', 'experimental_paper_opt_in'] = 'unsupported'
    paper_order_adapter: Literal['conditional', 'unsupported'] = 'unsupported'
    guarded_paper_execution: Literal['blocked', 'unsupported'] = 'unsupported'
    paper_execution: Literal['blocked'] = 'blocked'
    live_execution: Literal['blocked'] = 'blocked'
    notes: list[str] = Field(default_factory=list)


class PaperMarginPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    account: str = Field(min_length=3, max_length=64)
    con_id: int = Field(strict=True, gt=0, lt=2147483647)
    exchange: str = Field(min_length=1, max_length=64)
    action: Literal["BUY", "SELL"]
    quantity: float = Field(gt=0, strict=True, allow_inf_nan=False)
    limit_price: float = Field(strict=True, allow_inf_nan=False)


class PaperMarginPreviewResponse(BaseModel):
    account: str
    con_id: int
    security_type: str
    exchange: str
    initial_margin_change: str | None = None
    maintenance_margin_change: str | None = None
    equity_with_loan_change: str | None = None
    commission: str | None = None
    commission_currency: str | None = None
    warning: str | None = None
    warning_truncated: bool = False
    notice: str = ("Paper broker what-if estimate only; it is not an executable order, execution authorization, "
                   "independent risk control, or guarantee of final margin, currency or permissions.")


class ContractCapabilitiesResponse(BaseModel):
    products: list[ContractCapability]
    notice: str = ("Conditional means a software path exists; broker availability, account entitlements, "
                   "data completeness and execution permission are not verified. Unlisted types are not guaranteed. "
                   "The running deployment may differ from this build.")


class SupportedInstrumentTypesResponse(BaseModel):
    supported_instrument_types: list[InstrumentType]
    default_instrument_type: InstrumentType
    generic_tools_preferred: bool = True
    compatibility_wrappers: dict[str, list[str]] = {}


class QualifiedContractResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    con_id: int
    symbol: str
    exchange: str
    primary_exchange: str | None = None
    currency: str
    local_symbol: str | None = None
    trading_class: str | None = None


class PositionResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType | None = None
    sec_type: str = ""
    account: str
    con_id: int | None = Field(default=None, gt=0)
    symbol: str
    exchange: str
    primary_exchange: str | None = None
    local_symbol: str = ""
    trading_class: str = ""
    expiry: str = ""
    strike: float | None = None
    right: str = ""
    multiplier: str = ""
    currency: str
    position: float
    average_cost: float


class AccountValue(BaseModel):
    tag: str
    value: str
    currency: str
    account: str


class AccountSummaryResponse(BaseModel):
    account_values: list[AccountValue]


class AccountPnLResponse(BaseModel):
    account: str
    model_code: str = ""
    daily_pnl: float | None = None
    unrealized_pnl: float | None = None
    realized_pnl: float | None = None
    source: str = "ib_pnl_subscription"
    observed_at: str | None = None
    notice: str = "A recent callback is not proof of complete or continuously current account data."


class SymbolPnLResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    account: str
    model_code: str = ""
    con_id: int
    symbol: str
    exchange: str
    currency: str
    primary_exchange: str | None = None
    daily_pnl: float | None = None
    unrealized_pnl: float | None = None
    realized_pnl: float | None = None
    position: float | None = None
    value: float | None = None
    source: str = "ib_pnl_single_subscription"
    observed_at: str | None = None
    notice: str = "A recent callback is not proof of complete or continuously current position data."


class GenericContractPnLRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    con_id: int = Field(strict=True, gt=0, lt=2147483647)
    exchange: str = Field(min_length=1, max_length=64)
    account: str | None = Field(default=None, min_length=1, max_length=128)
    model_code: str = Field(default='', max_length=128)


class GenericContractPnLResponse(BaseModel):
    account: str
    model_code: str
    con_id: int
    sec_type: str
    symbol: str
    exchange: str
    contract_currency: str
    position: float | None = None
    value: float | None = None
    value_currency: str | None = None
    daily_pnl: float | None = None
    unrealized_pnl: float | None = None
    realized_pnl: float | None = None
    observed_at: str | None = None
    notice: str = ("Local receipt time is not broker data time; values, currencies, completeness and "
                   "freshness are not independently verified. P&L is not product risk or trading approval.")


class PnLSubscriptionItem(BaseModel):
    kind: str
    account: str
    model_code: str = ""
    con_id: int | None = None


class PnLSubscriptionsResponse(BaseModel):
    subscriptions: list[PnLSubscriptionItem]


class CancelPnLSubscriptionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    account: str = Field(min_length=1, max_length=128)
    model_code: str = Field(default='', max_length=128)
    con_id: int | None = Field(default=None, strict=True, gt=0, lt=2147483647)


class CancelPnLSubscriptionResponse(BaseModel):
    cancellation_requested: bool
    notice: str = ("Only the matching subscription on this connection is affected. "
                   "Broker-side cancellation acknowledgement is not established; no orders are canceled.")


class ConnectivityProbeTargetResponse(BaseModel):
    backend: Literal['gateway', 'tws']
    mode: Literal['paper', 'live']
    host: str
    port: int
    tcp_reachable: bool
    error: str | None = None


class ConnectivityProbeResponse(BaseModel):
    host: str
    port: int
    client_id: int
    tcp_reachable: bool
    ib_connected: bool
    handshake_error: str | None = None
    targets: list[ConnectivityProbeTargetResponse] = Field(default_factory=list)


class QualifiedStockContractResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    con_id: int
    symbol: str
    exchange: str
    primary_exchange: str | None = None
    currency: str
    local_symbol: str | None = None
    trading_class: str | None = None


class MarketQuoteResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    con_id: int | None = None
    exchange: str
    currency: str
    data_mode: str
    quote_available: bool = True
    has_two_sided_market: bool = False
    availability_note: str | None = None
    bid_received_at: datetime | None = None
    ask_received_at: datetime | None = None
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    close: float | None = None


class MarketSnapshotResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    con_id: int | None = None
    exchange: str
    currency: str
    primary_exchange: str | None = None
    data_mode: str
    quote_available: bool = True
    availability_note: str | None = None
    bid_received_at: datetime | None = None
    ask_received_at: datetime | None = None
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    close: float | None = None
    mid_price: float | None = None
    spread: float | None = None
    spread_bps: float | None = None
    day_change: float | None = None
    day_change_percent: float | None = None
    has_two_sided_market: bool
    quote_quality: str


class HistoricalBarResponse(BaseModel):
    time: str
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    average: float | None = None
    bar_count: int | None = None


class ComboHistoryRequest(ComboQuoteRequest):
    timeframe: str = Field(default="1 day", min_length=1, max_length=32)
    duration: str = Field(default="1 M", min_length=1, max_length=32)
    what_to_show: str = Field(default="TRADES", min_length=1, max_length=32)
    use_rth: bool = True
    max_bars: int = Field(default=500, ge=1, le=5000)


class GenericHistoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    contract: ContractDiscoveryRequest
    timeframe: str = Field(default="1 day", min_length=1, max_length=32)
    duration: str = Field(default="1 M", min_length=1, max_length=32)
    what_to_show: str = Field(default="TRADES", min_length=1, max_length=32)
    use_rth: bool = True
    max_bars: int = Field(default=500, ge=1, le=5000)


class ComboLegHistoryItem(BaseModel):
    leg: ContractComboLeg
    sec_type: str | None = None
    symbol: str | None = None
    currency: str | None = None
    total_bars: int = 0
    truncated: bool = False
    bars: list[HistoricalBarResponse] = Field(default_factory=list)
    error: str | None = None
    broker_error_codes: list[int] = Field(default_factory=list)


class ComboLegHistoryResponse(BaseModel):
    symbol: str
    currency: str
    exchange: str
    timeframe: str
    duration: str
    what_to_show: str
    use_rth: bool
    complete: bool
    session_consistent: bool
    legs: list[ComboLegHistoryItem]
    data_mode: str = "unknown"
    notice: str = ("Each leg is an independent broker history request, not a combo price or synchronized "
                   "execution quote. Bar timestamps, currencies and data availability can differ. "
                   "Results do not establish product risk, entitlement or execution support.")


class ComboHistoryResponse(BaseModel):
    symbol: str
    currency: str
    exchange: str
    legs: list[ContractComboLeg]
    timeframe: str
    duration: str
    what_to_show: str
    use_rth: bool
    total_bars: int
    truncated: bool
    bars: list[HistoricalBarResponse]
    representation: Literal["broker_combo", "independent_leg_histories"] = "broker_combo"
    leg_history: ComboLegHistoryResponse | None = None
    broker_combo_error_codes: list[int] = Field(default_factory=list)
    data_mode: str = "unknown"
    notice: str = ("Broker-returned combination bars are derived from leg data, not a separate traded combo history. "
                   "Availability depends on contract, venue, entitlements and broker retention; response limits do not cap upstream data; not execution approval.")


class GenericHistoryResponse(BaseModel):
    con_id: int
    sec_type: str
    symbol: str
    currency: str
    exchange: str
    timeframe: str
    duration: str
    what_to_show: str
    use_rth: bool
    total_bars: int
    truncated: bool
    bars: list[HistoricalBarResponse]
    data_mode: str = "unknown"
    notice: str = ("Data mode is unknown. The latest entries in broker-provided order are returned; "
                   "chronological order, freshness, entitlement and trading permission are not established. "
                   "The response limit does not limit the upstream broker response.")


class HistoricalBarsResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    exchange: str
    currency: str
    primary_exchange: str | None = None
    data_mode: str = "historical"
    timeframe: str
    duration: str
    what_to_show: str
    use_rth: bool
    bar_count: int
    bars: list[HistoricalBarResponse]


class NewsProviderResponse(BaseModel):
    code: str
    name: str


class NewsProvidersResponse(BaseModel):
    source: str = "ib"
    providers: list[NewsProviderResponse]


class HistoricalNewsRequest(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = Field(default=InstrumentType.STOCK)
    symbol: str = ""
    con_id: int | None = Field(default=None, strict=True, gt=0, lt=2147483647)
    contract_sec_type: str = Field(default="", max_length=24, pattern=r"^[A-Za-z+]*$")
    exchange: str = "SMART"
    currency: str = "USD"
    primary_exchange: str | None = None
    provider_codes: list[str] = Field(default_factory=list)
    start_date_time: str = ""
    end_date_time: str = ""
    total_results: int = Field(default=20, ge=1, le=300)

    @model_validator(mode="after")
    def require_contract_identity(self):
        if self.con_id is None and not self.symbol.strip():
            raise ValueError("Provide symbol or con_id")
        if self.con_id is None and self.contract_sec_type:
            raise ValueError("contract_sec_type requires con_id")
        if self.con_id is not None and self.symbol.strip():
            raise ValueError("Provide either symbol or con_id, not both")
        return self

    @field_validator("provider_codes", mode="before")
    @classmethod
    def normalize_provider_codes(cls, value: object) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            raw_items = value.split(",")
        elif isinstance(value, (list, tuple, set)):
            raw_items = list(value)
        else:
            raw_items = [value]

        normalized: list[str] = []
        for item in raw_items:
            token = str(item).strip().upper()
            if token and token not in normalized:
                normalized.append(token)
        return normalized


class HistoricalNewsHeadlineResponse(BaseModel):
    time: str
    provider_code: str
    article_id: str
    headline: str


class HistoricalNewsResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType | None = None
    symbol: str = ""
    con_id: int | None = None
    sec_type: str = ""
    exchange: str
    currency: str
    primary_exchange: str | None = None
    provider_codes: list[str] = Field(default_factory=list)
    start_date_time: str
    end_date_time: str
    total_results: int
    headline_count: int
    headlines: list[HistoricalNewsHeadlineResponse]
    source: str = "ib"


class NewsArticleResponse(BaseModel):
    provider_code: str
    article_id: str
    article_type: int
    article_text: str
    article_text_plain: str
    source: str = "ib"


class MultiTimeframeBarsResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    exchange: str
    currency: str
    primary_exchange: str | None = None
    data_mode: str = "historical"
    what_to_show: str
    use_rth: bool
    frames: dict[str, HistoricalBarsResponse]


class LevelMapResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    exchange: str
    currency: str
    primary_exchange: str | None = None
    data_mode: str = "historical"
    intraday_timeframe: str
    intraday_duration: str
    daily_duration: str
    what_to_show: str
    use_rth: bool
    current_price: float | None = None
    current_time: str | None = None
    session_open: float | None = None
    session_high: float | None = None
    session_low: float | None = None
    prior_close: float | None = None
    prior_day_high: float | None = None
    prior_day_low: float | None = None
    rolling_5d_high: float | None = None
    rolling_5d_low: float | None = None
    intraday_vwap: float | None = None
    range_first_open: float | None = None
    range_high: float | None = None
    range_low: float | None = None
    last_historical_bar_close: float | None = None
    last_historical_bar_time: str | None = None
    previous_daily_bar_close: float | None = None
    previous_daily_bar_high: float | None = None
    previous_daily_bar_low: float | None = None
    last_five_daily_bars_high: float | None = None
    last_five_daily_bars_low: float | None = None
    range_volume_weighted_average: float | None = None
    intraday_bar_count: int = 0
    daily_bar_count: int = 0
    notice: str = ("Range fields summarize returned historical bars, not a verified complete trading session. "
                   "Session, prior-session, live-price and VWAP fields are unavailable without verified coverage.")


class AccountRiskSnapshotResponse(BaseModel):
    account: str | None = None
    summary_source: Literal["request_scoped", "unavailable"] = "unavailable"
    summary_observed_at: datetime | None = None
    broker_value_freshness_verified: bool = False
    base_currency: str | None = None
    net_liquidation: float | None = None
    available_funds: float | None = None
    buying_power: float | None = None
    total_cash_value: float | None = None
    gross_position_value: float | None = None
    cushion: float | None = None
    position_count: int | None
    open_order_count: int | None
    connected_mode: str | None = None
    max_order_quantity: float
    paper_order_submission_enabled: bool
    paper_order_submission_configured: bool = False
    policy_mode: str | None = None
    notice: str = ("The summary observation time is local receipt time, not proof of broker-value freshness. "
                   "Broker collections may be incomplete; FX valuation and continuous freshness are not established.")


class PendingOrderFxQuoteEvidence(BaseModel):
    currency: str
    conversion_rate: float
    contract_id: int
    bid_received_at: datetime
    ask_received_at: datetime
    session_generation: int
    inverse: bool
    authorizes_execution: bool = False


class SymbolExposureResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    notice: str = "Only locally visible positions and orders are observed; completeness and freshness are not established."
    con_id: int | None = None
    exchange: str
    currency: str
    primary_exchange: str | None = None
    current_position: float
    average_cost: float | None = None
    open_buy_quantity: float
    open_sell_quantity: float
    open_order_count: int = 0
    highest_known_open_order_price: float | None = None
    open_orders_without_known_price: int = 0
    unmodeled_position_count: int = 0
    other_open_order_count: int = 0
    other_open_orders_unvalued: int = 0
    other_open_order_base_currency: str | None = None
    other_open_order_estimated_base_notional: float = 0
    other_open_order_fx_quotes: list[PendingOrderFxQuoteEvidence] = []
    net_open_order_quantity: float
    has_position: bool
    has_open_orders: bool
    directional_exposure: str
    order_visibility_notice: str = ("Visible-order and broker snapshots are point-in-time estimates, not complete order visibility, "
                                    "execution bounds, daily exposure, or LIVE readiness; manual or external orders may be absent "
                                    "or change immediately.")


class SymbolConflictResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    con_id: int | None = None
    conflict_detected: bool
    severity: str
    reasons: list[str] = []
    current_position: float
    open_buy_quantity: float
    open_sell_quantity: float


class PortfolioRiskItem(BaseModel):
    instrument_type: InstrumentType | None = None
    sec_type: str
    underlying_sec_type: str | None = None
    con_id: int
    multiplier: str = ""
    symbol: str
    currency: str
    position: float
    average_cost: float | None = None
    estimated_mark_price: float | None = None
    broker_market_value: float | None = None
    estimated_notional: float | None = None
    estimated_notional_basis: Literal[
        'broker_market_value', 'futures_mark_times_multiplier', 'cfd_mark_times_quantity'
    ] | None = Field(default=None, description=(
        "Basis for the estimated_notional value. Futures use absolute quantity × broker mark × contract multiplier "
        "as a gross-notional proxy, not as margin, maximum loss, or verified freshness."
    ))
    option_downside_scenario: Literal[
        'current_long_option_mark_value', 'short_put_strike_notional', 'short_call_unbounded',
        'short_futures_option_unbounded', 'current_long_warrant_mark_value',
        'short_warrant_downside_unmodeled', 'event_contract_payoff_unmodeled',
        'current_long_event_mark_value',
        'short_put_payoff_unverified', 'option_contract_classification_unverified',
        'current_long_iopt_market_value', 'short_iopt_downside_unmodeled'
    ] | None = Field(default=None, description=(
        "Conditional per-position OPT/FOP/WAR/IOPT scenario only; does not represent total risk, margin, freshness, or order approval."
    ))
    option_downside_estimate: float | None = Field(default=None, description=(
        "Scenario amount in contract currency. OPT/FOP scenarios require matching broker details that classify the contract. A long identified ForecastEx/CME event position may report its matched broker market value as current marked premium at risk only when the mark and value fit documented payout bounds; it does not model settlement or authorize trading. Long standard OPT/FOP/WAR positions use current mark value; long IOPT uses matched broker market value. Short standard OPT puts use strike notional. FOP shorts are marked unbounded, and short WAR/IOPT downside is unmodeled."
    ))
    futures_pnl_per_price_point: float | None = Field(default=None, description=(
        "Signed P&L sensitivity for a one-price-point move, in the contract currency; not total futures risk or margin."
    ))
    cfd_pnl_per_price_point: float | None = Field(default=None, description=(
        "Signed CFD P&L sensitivity for a one-price-point move, in contract currency, using IBKR's documented 1x CFD point value; not total risk or margin."
    ))
    notional_base_currency: float | None = None
    concentration_percent: float | None = None
    fx_conversion_source: Literal["same_currency", "live_paper_quote"] | None = None
    fx_conversion_rate: float | None = None
    fx_conversion_contract_id: int | None = None
    fx_conversion_bid_received_at: datetime | None = None
    fx_conversion_ask_received_at: datetime | None = None
    fx_conversion_inverse: bool | None = None


class PortfolioRiskSnapshotResponse(BaseModel):
    account: str | None = None
    summary_source: Literal["request_scoped", "unavailable"] = "unavailable"
    summary_observed_at: datetime | None = None
    broker_value_freshness_verified: bool = False
    base_currency: str | None = None
    valuation_complete: bool = False
    broker_snapshot_verified: bool = False
    notice: str = ("Arithmetic completeness describes matching position and portfolio rows only; broker freshness, "
                   "account-wide FX balances and product risk are not verified. Do not use for trade authorization.")
    warnings: list[str] = []
    net_liquidation: float | None = None
    total_gross_notional: float | None = None
    largest_position_symbol: str | None = None
    largest_position_notional: float | None = None
    largest_position_concentration_percent: float | None = None
    items: list[PortfolioRiskItem]


class CashSizingRequest(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = Field(default=InstrumentType.STOCK)
    symbol: str
    currency: str = "USD"
    reference_price: float = Field(gt=0, allow_inf_nan=False)
    budget_type: str = Field(pattern="^(cash|buying_power_percent|net_liquidation_percent)$")
    budget_value: float = Field(gt=0, allow_inf_nan=False)
    current_position: float = Field(default=0, allow_inf_nan=False)


class CashSizingResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    reference_price: float
    budget_type: str
    budget_value: float
    notional_budget: float
    budget_currency: str
    account: str | None = None
    fx_conversion_source: Literal['same_currency', 'live_paper_quote'] | None = None
    fx_conversion_rate: float | None = None
    fx_conversion_contract_id: int | None = None
    fx_conversion_bid_received_at: datetime | None = None
    fx_conversion_ask_received_at: datetime | None = None
    fx_conversion_inverse: bool | None = None
    quantity_unit: Literal['shares', 'base_currency_units']
    max_whole_shares: int
    current_position: float
    projected_position: float
    warnings: list[str] = []
    notice: str = ("Theoretical sizing based on supplied price and position; not a risk approval, "
                   "broker buying-power guarantee, or check of lot sizes, fees, and execution price.")


class PolicyProfileResponse(BaseModel):
    policy_mode: str
    connected_mode: str | None = None
    target_mode: str
    max_trade_notional: float
    max_position_notional: float
    max_symbol_concentration_pct: float
    max_daily_new_exposure: float
    daily_exposure_accounting_available: bool = False
    daily_exposure_notice: str = "The configured daily threshold currently limits an estimated gross exposure, not cumulative daily exposure."
    max_open_orders_per_symbol: int
    block_delayed_market_orders: bool
    risk_allow_orders_without_quote: bool
    max_market_spread_bps: float
    require_limit_for_wide_spread: bool
    wide_spread_bps: float
    require_approval_for_all: bool
    approval_trade_notional: float
    paper_order_submission_enabled: bool
    live_order_submission_enabled: bool
    paper_order_submission_configured: bool = False
    live_order_submission_configured: bool = False
    submission_status_notice: str = "Paper submission is blocked pending account-value and FX verification; LIVE is blocked."


class ExecutionGuardrailsResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    con_id: int | None = None
    action: str
    quantity: float
    order_type: str
    limit_price: float | None = None
    stop_price: float | None = None
    time_in_force: str
    allowed: bool
    policy_decision: str
    approval_required: bool
    severity: str
    warnings: list[str] = []
    blockers: list[str] = []
    checks: list[str] = []
    estimated_notional: float | None = None
    estimated_resulting_position_notional: float | None = None
    notional_currency: str | None = None
    account: str | None = None
    base_currency: str | None = None
    exchange_rate_to_base: float | None = None
    fx_conversion_source: Literal["same_currency", "live_paper_quote"] | None = None
    fx_conversion_contract_id: int | None = None
    fx_conversion_session_generation: int | None = None
    fx_conversion_bid_received_at: datetime | None = None
    fx_conversion_ask_received_at: datetime | None = None
    fx_conversion_inverse: bool | None = None
    other_open_order_fx_quotes: list[PendingOrderFxQuoteEvidence] = []
    account_summary_source: Literal["request_scoped", "unavailable"] = "unavailable"
    account_summary_observed_at: datetime | None = None
    estimated_notional_base: float | None = None
    estimated_resulting_position_notional_base: float | None = None
    concentration_after_trade_percent: float | None = None
    execution_quality: str | None = None
    bid_received_at: datetime | None = None
    ask_received_at: datetime | None = None


class OrderAdvisorResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    action: str
    quantity: float
    recommended_order_type: str
    suggested_limit_price: float | None = None
    reference_price: float | None = None
    data_mode: str
    approval_required: bool = False
    rationale: list[str] = []
    warnings: list[str] = []
    blockers: list[str] = []


class TradeCandidateEvaluationResponse(BaseModel):
    market_snapshot: MarketSnapshotResponse
    symbol_exposure: SymbolExposureResponse
    guardrails: ExecutionGuardrailsResponse
    advice: OrderAdvisorResponse


class ApprovalDecisionRequest(BaseModel):
    note: str | None = None
    actor: str | None = None


class ApprovalMandateRequest(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = Field(default=InstrumentType.STOCK)
    target_mode: str = Field(default="paper", pattern="^(paper|live|auto)$")
    symbols: list[str] = Field(default_factory=list)
    contract_ids: list[Annotated[int, Field(strict=True, gt=0, lt=2147483647)]] = Field(min_length=1, max_length=100)
    actions: list[str] = Field(default_factory=list)
    max_order_notional: float = Field(gt=0, allow_inf_nan=False)
    max_uses: int = Field(default=1, ge=1)
    expires_in_seconds: int | None = Field(default=None, gt=0)
    requester: str | None = None
    request_source: str | None = None
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    strategy_id: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("contract_ids")
    @classmethod
    def unique_contract_ids(cls, values: list[int]) -> list[int]:
        if len(values) != len(set(values)):
            raise ValueError("Contract IDs must be unique")
        return values


class OcaPairApprovalScope(InstrumentTypeAwareModel):
    model_config = ConfigDict(extra="forbid")
    scope_version: Literal[1, 2] = 1
    order_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    target_mode: Literal["paper"] = "paper"
    account: str = Field(min_length=3, max_length=64)
    base_currency: str = Field(pattern=r"^[A-Z]{3}$")
    con_id: int = Field(strict=True, gt=0, lt=2147483647)
    instrument_type: InstrumentType
    symbol: str = Field(min_length=1, max_length=64)
    exchange: str = Field(min_length=1, max_length=64)
    currency: str = Field(min_length=1, max_length=12)
    primary_exchange: str | None = Field(default=None, max_length=64)
    quantity: float = Field(gt=0, allow_inf_nan=False)
    take_profit_price: float = Field(gt=0, allow_inf_nan=False)
    stop_loss_price: float = Field(gt=0, allow_inf_nan=False)
    time_in_force: Literal["DAY", "GTC"]
    client_request_id: str = Field(min_length=1, max_length=128)
    requester: str | None = None
    request_source: str | None = None
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    strategy_id: str | None = Field(default=None, min_length=1, max_length=128)
    estimated_combined_notional_base: float = Field(gt=0, allow_inf_nan=False)
    estimated_position_base: float = Field(ge=0, allow_inf_nan=False)
    estimated_concentration_percent: float = Field(ge=0, allow_inf_nan=False)
    estimated_gross_proxy_base: float = Field(ge=0, allow_inf_nan=False)
    preview_observed_at: datetime
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    authorizes_execution: Literal[False] = False
    notice: str = ("This is a one-use request for pair-specific approval, not execution authorization. "
                   "These non-atomic estimates do not bound prices or prove complete risk; OCA submission remains blocked.")


class ApprovalMandateResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    scope_kind: Literal["single_order", "oca_pair"] = "single_order"
    oca_pair_scope: OcaPairApprovalScope | None = None
    mandate_id: str
    status: str
    created_at: str
    expires_at: str
    target_mode: str
    symbols: list[str] = []
    contract_ids: list[int] = Field(default_factory=list)
    actions: list[str] = []
    max_order_notional: float
    account: str | None = None
    base_currency: str | None = None
    max_uses: int
    uses_consumed: int
    note: str | None = None
    requester: str | None = None
    approved_by: str | None = None


class AuditEventResponse(BaseModel):
    event_id: str
    event_type: str
    created_at: str
    actor: str | None = None
    requester: str | None = None
    request_source: str | None = None
    agent_id: str | None = None
    run_id: str | None = None
    strategy_id: str | None = None
    symbol: str | None = None
    order_id: str | None = None
    client_request_id: str | None = None
    approval_id: str | None = None
    status: str | None = None
    policy_decision: str | None = None
    payload: dict[str, object]


class AuditBehaviorBreakdownItem(BaseModel):
    key: str
    total_events: int
    submitted_orders: int
    approvals_created: int
    approvals_approved: int
    approvals_rejected: int
    policy_block_events: int
    unique_symbols: list[str] = []


class AuditBehaviorSummaryResponse(BaseModel):
    total_events: int
    submitted_orders: int
    approvals_created: int
    approvals_approved: int
    approvals_rejected: int
    policy_block_events: int
    unique_agents: int
    unique_runs: int
    unique_strategies: int
    unique_symbols: list[str] = []
    top_event_types: dict[str, int] = {}
    breakdown_dimension: str | None = None
    breakdown: list[AuditBehaviorBreakdownItem] = []


class OrderReplaceRequest(BaseModel):
    order_id: str
    client_request_id: str | None = Field(default=None, min_length=1, max_length=128)
    quantity: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    limit_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    stop_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    time_in_force: str | None = Field(default=None, pattern="^(DAY|GTC)$")


class ReplacementObservation(BaseModel):
    account: str
    client_id: int
    order_id: str
    perm_id: int
    contract_id: int
    action: str
    order_type: str
    observed_status: str
    filled: float
    remaining: float
    original_quantity: float
    proposed_quantity: float
    original_price: float
    proposed_price: float
    original_time_in_force: str
    proposed_time_in_force: str
    quantity_increased: bool
    original_remaining_price_quantity: float = Field(ge=0, allow_inf_nan=False)
    proposed_remaining_price_quantity: float = Field(ge=0, allow_inf_nan=False)
    remaining_price_quantity_increased: bool
    authorizes_execution: Literal[False] = False
    notice: str = ("Observation only. Remaining price times quantity excludes multipliers, currency conversion, fees and fills. "
                   "Stop prices are triggers. Price, exposure, approval and broker state require independent verification.")


class OcaLegJournalObservation(BaseModel):
    leg_index: Literal[0, 1]
    broker_reference: str
    state: Literal["planned", "attempted"]
    updated_at: str


class UnresolvedSubmissionIntent(BaseModel):
    request_id: str
    operation: str
    account: str | None
    broker_reference: str | None = None
    created_at: str
    request: dict[str, object]
    oca_legs: list[OcaLegJournalObservation] | None = None


class UnresolvedSubmissionIntentsResponse(BaseModel):
    intents: list[UnresolvedSubmissionIntent]
    notice: str = ("Local journal states are not broker acknowledgements, fills, or proof of non-submission. "
                   "Missing leg records are not proof of safety; verify independently with the broker.")


class ExecutionGuardStatus(BaseModel):
    held: bool
    guard_id: str | None = None
    operation: str | None = None
    created_at: str | None = None
    phase: str | None = None
    unresolved_intents: int
    notice: str = ("A pre-effect phase is only a recovery candidate; the owner lock and journal must also be checked. "
                   "Any possible broker side effect or legacy guard requires separate investigation.")


class PreEffectGuardRecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    guard_id: str = Field(pattern=r"^[a-f0-9]{24}$")
    actor: str = Field(min_length=1, max_length=128)


class ObservedSubmissionOrder(BaseModel):
    order_id: str
    order_reference: str
    status: str
    contract_id: int
    source: Literal["open", "completed"] = "open"


class ObservedSubmissionFill(BaseModel):
    execution_id: str
    order_reference: str
    order_id: str
    quantity: float | None = None
    price: float | None = None


class SubmissionBrokerObservation(BaseModel):
    request_id: str
    account: str
    broker_reference: str | None
    orders: list[ObservedSubmissionOrder]
    completed_orders: list[ObservedSubmissionOrder] = Field(default_factory=list)
    completed_orders_observed_at_least: int = 0
    completed_orders_truncated: bool = False
    fills: list[ObservedSubmissionFill]
    observed_at: datetime
    notice: str = ("Open and API-only completed orders come from bounded broker snapshots; executions come from a request-scoped snapshot. "
                   "Missing records do not prove an order "
                   "was not accepted; this observation does not resolve the journal or authorize trading.")


class OrderCancellationResponse(BaseModel):
    order_id: str
    status: str
    notice: str = "Cancellation requested; confirm final status with the broker."


class CancelAllOrdersResponse(BaseModel):
    requested_order_ids: list[str]
    count: int
    notice: str = ("IDs are cancellation requests, not confirmed cancellations; "
                   "check broker state, including after errors or disconnects.")


class OrderStatusResponse(BaseModel):
    instrument_type: InstrumentType | None = None
    sec_type: str | None = None
    contract_id: int | None = None
    account: str
    client_id: int | None = None
    perm_id: int | None = None
    order_id: str
    status: str
    symbol: str | None = None
    action: str | None = None
    order_type: str | None = None
    quantity: float | None = None
    limit_price: float | None = None
    stop_price: float | None = None
    time_in_force: str | None = None
    source: str
    message: str | None = None


class LegacyFillAuditResponse(BaseModel):
    """Inventory of legacy local observations, without broker identity claims."""
    inspected_count: int = Field(ge=0)
    filled_claim_count: int = Field(ge=0)
    missing_permanent_id_count: int = Field(ge=0)
    repeated_payload_count: int = Field(ge=0)
    invalid_payload_count: int = Field(ge=0)
    truncated: bool
    broker_reconciled: Literal[False] = False
    authorizes_trading: Literal[False] = False
    notice: str = ("Legacy fill events may lack account, client and execution identity. "
                   "Repeated payloads are not proof of duplicate executions. "
                   "Independent broker history is required to establish final order status.")


class LegacyMissingAuditResponse(BaseModel):
    inspected_count: int = Field(ge=0)
    missing_status_count: int = Field(ge=0)
    missing_event_count: int = Field(ge=0)
    filled_claim_count: int = Field(ge=0)
    missing_scoped_identity_count: int = Field(default=0, ge=0)
    invalid_payload_count: int = Field(default=0, ge=0)
    truncated: bool
    broker_reconciled: Literal[False] = False
    authorizes_trading: Literal[False] = False
    notice: str = ("BrokerMissing records describe absence from an incomplete observation. "
                   "They do not prove cancellation, completion or absence of an order.")


class OrderLifecycleEventResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType | None = InstrumentType.STOCK
    event_id: str
    order_id: str
    symbol: str | None = None
    action: str | None = None
    order_type: str | None = None
    quantity: float | None = None
    limit_price: float | None = None
    stop_price: float | None = None
    time_in_force: str | None = None
    latest_status: str | None = None
    client_request_id: str | None = None
    source_event_type: str
    updated_at: str
    payload: dict[str, object]
    notice: str | None = None


class MarketSessionStatusResponse(BaseModel):
    market: str
    timezone: str | None
    current_time: str
    session: str
    is_open: bool | None
    liquid_open: bool | None = None
    allows_market_orders: bool | None = None
    allows_limit_orders: bool | None = None
    contract_id: int | None = None
    exchange: str | None = None
    source: str = "unverified"
    next_session_transition: str | None = None
    notice: str = ("Broker schedules are indicative and can be incomplete or stale; they do not establish "
                   "order-type eligibility, permissions, market-data freshness or execution approval.")


class BrokerReconciliationResponse(BaseModel):
    connected: bool
    connected_mode: str | None = None
    broker_open_order_count: int
    broker_position_count: int
    # Row counts preserve collisions between accounts and clients. ID lists
    # below are display summaries and can contain fewer distinct values.
    unmatched_broker_order_row_count: int = 0
    unmatched_local_active_row_count: int = 0
    local_identity_missing_count: int = 0
    legacy_broker_missing_event_count: int = 0
    local_missing_identity_fields: dict[str, int] = Field(default_factory=dict)
    local_identity_ambiguous_count: int = 0
    local_identity_not_observed_count: int = 0
    broker_identity_missing_count: int = 0
    broker_identity_ambiguous_count: int = 0
    broker_identity_not_recorded_count: int = 0
    unknown_broker_order_ids: list[str] = []
    stale_local_active_order_ids: list[str] = []
    unexpected_position_symbols: list[str] = []
    reconciliation_complete: bool = False
    healthy: bool
    summary: list[str] = []


class PositionSnapshotResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    snapshot_id: str
    symbol: str
    account: str | None = None
    exchange: str | None = None
    currency: str | None = None
    position: float
    average_cost: float | None = None
    captured_at: str
    source: str


class ExecutionQualityResponse(BaseModel):
    instrument_type: InstrumentType | None = None
    account: str
    client_id: int
    perm_id: int
    sec_type: str
    contract_id: int
    order_id: str
    symbol: str
    action: str | None = None
    order_type: str | None = None
    quantity: float | None = None
    submitted_limit_price: float | None = None
    fill_price: float | None = None
    reference_price: float | None = None
    estimated_slippage: float | None = None
    estimated_slippage_bps: float | None = None
    data_mode: str | None = None
    quality: str
    observed_fill_count: int
    observed_fill_quantity: float
    execution_ids: list[str]
    coverage: str = "cached_session_only"
    notes: list[str] = []


class ExecutionReportResponse(BaseModel):
    instrument_type: InstrumentType | None = None
    sec_type: str
    contract_id: int
    account: str
    execution_id: str | None = None
    client_id: int | None = None
    order_reference: str | None = None
    symbol: str
    side: str
    shares: float
    price: float
    time: str
    order_id: str | None = None
    perm_id: str | None = None
    notice: str = ("Cached execution observation only; a fill may be partial, corrected or incomplete. "
                   "This does not establish final order status or broker history completeness.")


class BrokerExecutionLegObservation(BaseModel):
    contract_id: int | None = None
    ratio: int | None = None
    action: str
    exchange: str
    open_close: int | None = None
    short_sale_slot: int | None = None
    designated_location: str
    exempt_code: int | None = None


class BrokerExecutionDeltaNeutralObservation(BaseModel):
    contract_id: int = Field(strict=True, ge=0, lt=2147483647)
    delta: float = Field(allow_inf_nan=False)
    price: float = Field(allow_inf_nan=False)


class BrokerExecutionObservation(BaseModel):
    execution_id: str
    account: str
    client_id: int | None = None
    order_id: int | None = None
    permanent_id: int | None = None
    order_reference: str | None = None
    contract_id: int | None = None
    security_type: str
    symbol: str
    local_symbol: str
    trading_class: str
    contract_exchange: str
    execution_exchange: str
    expiry: str
    strike: str | None = None
    right: str = ""
    combo_legs: list[BrokerExecutionLegObservation] = Field(default_factory=list)
    combo_legs_observed_count: int | None = None
    combo_legs_truncated: bool = False
    delta_neutral: BrokerExecutionDeltaNeutralObservation | None = None
    currency: str
    multiplier: str
    model_code: str = ""
    side: str
    quantity: str
    price: str
    pending_price_revision: bool | None = None
    executed_at: str | None = None


class BrokerExecutionSnapshot(BaseModel):
    account: str
    broker_mode: Literal["paper", "live"] | None = None
    observed_at: datetime
    requested_since: datetime | None = None
    observed_count: int
    observed_count_is_lower_bound: bool = False
    truncated: bool
    executions: list[BrokerExecutionObservation]
    possible_correction_groups: list[list[str]] = Field(default_factory=list)
    history_complete: bool = False
    authorizes_trading: bool = False
    notice: str = ("The request uses a bounded seven-day UTC lookback; returned history is limited by account permissions, API session and TWS/Gateway history settings; "
                   "an empty result is not proof of complete history. A separate client ID is used and may have different visibility. "
                   "When truncated, observed_count is a lower bound. Mode reflects the connection target, not independent account verification. "
                   "Possible correction groups preserve the original records and IDs; they are not resolved or a count of effective fills. "
                   "Contract metadata, combination legs and delta-neutral terms may be missing or incomplete; this observation does not reconcile the ledger or establish order status.")


class ReservationAuditResponse(BaseModel):
    reservation_count: int = Field(ge=0)
    linked_reservation_count: int = Field(ge=0)
    unlinked_fill_count: int = Field(ge=0)
    unknown_request_fill_count: int = Field(ge=0)
    over_reservation_count: int = Field(ge=0)
    terminal_without_linked_fill_count: int = Field(ge=0)
    reconciled: Literal[False] = False
    authorizes_execution: Literal[False] = False


class DailyExposureReadResponse(BaseModel):
    broker_mode: Literal["paper", "live"]
    currency: str
    trading_day: str
    reserved_micros: int = Field(ge=0)
    filled_micros: int = Field(ge=0)
    observed_at: datetime
    reservation_audit: ReservationAuditResponse
    reconciled: Literal[False] = False
    authorizes_execution: Literal[False] = False
    authorizes_live_execution: Literal[False] = False
    notice: str = ("Local gross fills and full reservations may overlap. Broker coverage and "
                   "reconciliation are unverified. Totals and audit are separate local snapshots. "
                   "Amounts are base-currency millionths.")


class BrokerLedgerComparisonResponse(BaseModel):
    """Counts only; execution/account identifiers are deliberately not returned."""
    attributable_execution_count: int = Field(default=0, ge=0, le=2000)
    broker_mode: Literal["paper", "live"]
    broker_observed_at: datetime
    compared_at: datetime
    observed_count: int = Field(ge=0, le=2000)
    local_total_count: int = Field(ge=0)
    exact_evidence_count: int = Field(ge=0)
    observed_not_recorded_count: int = Field(ge=0)
    conflicting_count: int = Field(ge=0)
    local_not_observed_count: int = Field(ge=0)
    samples_truncated: bool
    history_complete: Literal[False] = False
    reconciled: Literal[False] = False
    authorizes_trading: Literal[False] = False
    authorizes_live_execution: Literal[False] = False
    notice: str = (
        "Broker execution visibility may be incomplete. Local records outside the broker observation window "
        "are not proven missing, and a zero difference is not reconciliation or trading authorization."
    )


class OrderPreviewRequest(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = Field(default=InstrumentType.STOCK)
    symbol: str
    action: str = Field(pattern="^(BUY|SELL)$")
    quantity: float = Field(gt=0, allow_inf_nan=False)
    position_intent: str = Field(default="auto", pattern="^(auto|reduce|open_short)$")
    exchange: str = "SMART"
    currency: str = "USD"
    primary_exchange: str | None = None
    order_type: str = Field(default="MKT", pattern="^(MKT|LMT|STP|STP LMT|BRACKET)$")
    limit_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    stop_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    take_profit_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    entry_limit_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    time_in_force: str = Field(default="DAY", pattern="^(DAY|GTC)$")
    requester: str | None = None
    request_source: str | None = None
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    strategy_id: str | None = Field(default=None, min_length=1, max_length=128)
    approval_mode: str = Field(default="policy", pattern="^(policy|force_approval)$")
    client_request_id: str | None = Field(default=None, min_length=1, max_length=128)


class OrderPreviewResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    symbol: str
    action: str
    quantity: float
    order_type: str
    limit_price: float | None = None
    stop_price: float | None = None
    take_profit_price: float | None = None
    entry_limit_price: float | None = None
    time_in_force: str
    warnings: list[str] = []
    eligible_for_submission: bool


class OrderSubmissionResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = InstrumentType.STOCK
    order_id: str
    status: str
    symbol: str
    action: str
    quantity: float
    order_type: str
    limit_price: float | None = None
    stop_price: float | None = None
    take_profit_price: float | None = None
    time_in_force: str
    client_request_id: str | None = None
    broker_account: str | None = None
    broker_client_id: int | None = None
    broker_perm_id: int | None = None
    broker_contract_id: int | None = None
    idempotent_replay: bool = False


class ClosePositionRequest(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = Field(default=InstrumentType.STOCK)
    symbol: str
    exchange: str = "SMART"
    currency: str = "USD"
    primary_exchange: str | None = None
    time_in_force: str = Field(default="DAY", pattern="^(DAY|GTC)$")
    requester: str | None = None
    request_source: str | None = None
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    strategy_id: str | None = Field(default=None, min_length=1, max_length=128)
    client_request_id: str | None = Field(default=None, min_length=1, max_length=128)


class OpenPositionRequest(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = Field(default=InstrumentType.STOCK)
    symbol: str
    side: str = Field(pattern="^(long|short)$")
    quantity: float = Field(gt=0, allow_inf_nan=False)
    exchange: str = "SMART"
    currency: str = "USD"
    primary_exchange: str | None = None
    entry_order_type: str = Field(default="MKT", pattern="^(MKT|LMT|STP|STP LMT|BRACKET)$")
    limit_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    stop_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    take_profit_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    entry_limit_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    time_in_force: str = Field(default="DAY", pattern="^(DAY|GTC)$")
    requester: str | None = None
    request_source: str | None = None
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    strategy_id: str | None = Field(default=None, min_length=1, max_length=128)
    approval_mode: str = Field(default="policy", pattern="^(policy|force_approval)$")
    client_request_id: str | None = Field(default=None, min_length=1, max_length=128)


class ReducePositionRequest(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = Field(default=InstrumentType.STOCK)
    symbol: str
    quantity: float = Field(gt=0, allow_inf_nan=False)
    exchange: str = "SMART"
    currency: str = "USD"
    primary_exchange: str | None = None
    time_in_force: str = Field(default="DAY", pattern="^(DAY|GTC)$")
    requester: str | None = None
    request_source: str | None = None
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    strategy_id: str | None = Field(default=None, min_length=1, max_length=128)
    client_request_id: str | None = Field(default=None, min_length=1, max_length=128)


class PositionExitOcaRequest(InstrumentTypeAwareModel):
    instrument_type: InstrumentType = Field(default=InstrumentType.STOCK)
    symbol: str
    quantity: float = Field(gt=0, allow_inf_nan=False)
    take_profit_price: float = Field(gt=0, allow_inf_nan=False)
    stop_loss_price: float = Field(gt=0, allow_inf_nan=False)
    exchange: str = "SMART"
    currency: str = "USD"
    primary_exchange: str | None = None
    time_in_force: str = Field(default="DAY", pattern="^(DAY|GTC)$")
    requester: str | None = None
    request_source: str | None = None
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    strategy_id: str | None = Field(default=None, min_length=1, max_length=128)
    client_request_id: str | None = Field(default=None, min_length=1, max_length=128)
    approval_mandate_id: str | None = Field(default=None, min_length=1, max_length=64, exclude=True)


class OcaPairApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order: PositionExitOcaRequest
    expires_in_seconds: int | None = Field(default=None, gt=0, le=3600)


class OcaPairRiskPreviewResponse(BaseModel):
    account: str
    con_id: int
    observed_position: float
    observed_open_sell_quantity: float
    quantity_per_leg: float
    both_legs_and_observed_sells_position: float
    potential_short_quantity: float
    combined_estimated_notional_base: float | None = None
    combined_estimated_position_base: float | None = None
    estimated_pair_concentration_percent: float | None = None
    estimated_pair_gross_proxy_base: float | None = None
    estimate_base_currency: str | None = None
    pair_approval_may_be_required: bool | None = None
    partial_pair_policy_blockers: list[str] = Field(default_factory=list)
    take_profit_guardrails: ExecutionGuardrailsResponse
    stop_loss_guardrails: ExecutionGuardrailsResponse
    observed_at: datetime
    pair_approval_verified: Literal[False] = False
    authorizes_execution: Literal[False] = False
    notice: str = ("Independent full fills of both OCA legs and observed pending sells are a scenario, "
                   "not a bound on execution, broker visibility, price or future position. Observations are not atomic. Per-leg guardrails "
                   "and combined estimates do not establish full pair limits or approval. Aggregate notional "
                   "is twice the larger observed leg estimate. Position, concentration and gross are partial proxies, "
                   "not price bounds, complete broker exposure or cumulative daily exposure. "
                   "OCA submission remains blocked.")


class PositionActionPlanResponse(BaseModel):
    normalized_order: OrderPreviewRequest
    preview: OrderPreviewResponse
    guardrails: ExecutionGuardrailsResponse
    advice: OrderAdvisorResponse


class OpenOrderResponse(InstrumentTypeAwareModel):
    instrument_type: InstrumentType | None = None
    sec_type: str = ""
    con_id: int | None = Field(default=None, gt=0)
    local_symbol: str = ""
    trading_class: str = ""
    expiry: str = ""
    strike: float | None = None
    right: str = ""
    multiplier: str = ""
    order_id: str
    perm_id: str
    client_id: int
    symbol: str
    exchange: str
    currency: str
    action: str
    order_type: str
    total_quantity: float
    limit_price: float | None = None
    stop_price: float | None = None
    time_in_force: str | None = None
    status: str
