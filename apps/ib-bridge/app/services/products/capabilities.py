"""Software path inventory; this does not assert broker entitlements."""
import re

from app.models.trading import ContractCapabilitiesResponse, ContractCapability

_SEC_TYPE = re.compile(r"^[A-Z+]{1,24}$")
_SEC_TYPE_INPUT = re.compile(r"^[A-Za-z+]{1,24}$", flags=re.ASCII)


def contract_capabilities(sec_type: str | None = None) -> ContractCapabilitiesResponse:
    products = [
        ("STK", "Stock or ETF"), ("CASH", "Foreign exchange"),
        ("OPT", "Option"), ("FUT", "Future"), ("FOP", "Future option"),
        ("CONTFUT", "Continuous future"), ("IND", "Index"), ("CFD", "CFD"),
        ("BOND", "Bond"), ("CMDTY", "Commodity"), ("FUND", "Mutual fund"),
        ("WAR", "Warrant"), ("IOPT", "Warrant or structured option"),
        ("BAG", "Combination"), ("CRYPTO", "Cryptocurrency"),
        ("NEWS", "News provider selector"),
        ("EVENT", "Unsupported constructor selector, not a TWS security type"),
        ("EC", "CME event contract returned by the broker; request through FOP or conId"),
    ]
    result = []
    for product_sec_type, description in products:
        item = ContractCapability(sec_type=product_sec_type, description=description)
        if product_sec_type == "EVENT":
            item.discovery = "conditional"
            item.generic_quote = "unsupported"
            item.generic_history = "unsupported"
            item.generic_position_pnl = "unsupported"
            item.portfolio_read = "unsupported"
            item.open_orders_read = "unsupported"
            item.risk_preview = "unsupported"
            item.paper_margin_preview = "unsupported"
            item.notes.append(
                "EVENT is an ib_async discovery alias, not a TWS security type. It maps to OPT on ForecastEx "
                "or Kalshi and FOP on CME venues, then filters broker results to identified event contracts. "
                "Discovery is conditional on a supported exchange, specific identity, and broker metadata. "
                "Generic data paths and execution remain unsupported."
            )
            result.append(item)
            continue
        if product_sec_type == "EC":
            item.risk_preview = "conditional"
            item.paper_margin_preview = "experimental_paper_opt_in"
            item.notes.append(
                "EC is an ib_async discovery alias for CME event contracts and maps to TWS FOP. Generic discovery "
                "by conId, quotes, history, portfolio, open-order and position-PnL reads are conditional on "
                "a unique broker match and entitlement. Request discovery with canonical FOP fields, including "
                "an EC-prefixed tradingClass when needed. Event risk remains conditional on verified payout "
                "metadata; Paper margin preview is opt-in, and order execution remains blocked."
            )
            result.append(item)
            continue
        if product_sec_type not in {"BAG", "CONTFUT", "NEWS"}:
            item.paper_margin_preview = "experimental_paper_opt_in"
            item.notes.append("Paper-only what-if requires explicit opt-in, a unique contract, a broker-confirmed venue and LMT support; this is not product-aware risk or execution approval.")
        if product_sec_type in {'STK', 'CASH'}:
            item.risk_preview = 'estimate_only'
            item.paper_order_adapter = 'conditional'
            item.guarded_paper_execution = 'blocked'
            item.notes.append('Stock and FX Paper order adapters exist, but submission is currently hard-blocked until account values and account-wide FX exposure are independently verified; this build has no runtime override.')
            item.notes.append('Risk preview is incomplete and is not execution approval.')
        elif product_sec_type == 'FUND':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk may include the matched broker-reported position market value in gross notional, converted with a live account-bound Paper FX quote when needed. This is advisory valuation only; freshness, fund-specific loss scenarios, margin, and order authorization are not established.')
        elif product_sec_type == 'IND':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk may include the uniquely matched broker-reported index position market value in gross notional, converted with a live account-bound Paper FX quote when needed. Index level is not treated as contract notional; freshness, index-specific derivatives risk, margin, and order authorization are not established.')
        elif product_sec_type == 'CRYPTO':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk may include the uniquely matched broker-reported cryptocurrency position market value, converted with a live account-bound Paper FX quote when needed. IBKR contract IDs differ by listing exchange and account access varies by provider; this does not establish liquidity, custody, crypto-specific loss scenarios, freshness, margin, or order authorization.')
        elif product_sec_type == 'BOND':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk may include the matched broker-reported total market value in gross notional, converted with a live account-bound Paper FX quote when needed. It does not infer face value or bond-specific rate, credit, accrued-interest, or liquidity risk; freshness, margin, and order authorization are not established.')
        elif product_sec_type == 'CMDTY':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk may include the matched broker-reported total market value for a spot commodity, converted with a live account-bound Paper FX quote when needed. This does not cover futures or product-specific delivery, concentration, freshness, margin, or order authorization.')
        elif product_sec_type == 'OPT':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk checks matching broker contract details for event metadata on up to 32 unique OPT positions. missing, ambiguous, or over-limit classification suppresses the event numeric scenario. For an identified long ForecastEx event contract, it may report the matched broker market value as current marked premium at risk only when USD payout metadata, whole-contract quantity, unit mark, multiplier arithmetic, and total value satisfy the documented payout bound. Event payoff and settlement remain unmodeled; short or inconsistent event positions receive no numeric scenario. Standard options may report a long-mark value, short-put strike notional, or unbounded short-call scenario. These position-level scenarios are not total portfolio risk, margin, freshness verification, or order authorization.')
        elif product_sec_type == 'FOP':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk checks matching broker contract details for event metadata on up to 32 unique FOP positions. missing, ambiguous, or over-limit classification suppresses the event numeric scenario. For an identified long CME event contract, it may report the matched broker market value as current marked premium at risk only when USD payout metadata, whole-contract quantity, unit mark, multiplier arithmetic, and total value satisfy the documented payout bound. Event payoff and settlement remain unmodeled; short or inconsistent event positions receive no numeric scenario. Standard futures options may report current mark value for a long position or mark short downside unbounded. These position-level scenarios are not total portfolio risk, margin, lifecycle treatment, freshness verification, or order authorization.')
        elif product_sec_type == 'FUT':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk may report signed contract-currency P&L sensitivity per one price point and an absolute marked gross-notional proxy (quantity × broker mark × contract multiplier) for a uniquely matched position. The notional proxy is not margin, maximum loss, freshness verification, or order authorization.')
        elif product_sec_type == 'WAR':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk may report current marked value for a matched long warrant, or explicitly leave short-warrant downside unmodeled. This is not total exposure, margin, freshness verification, or order authorization.')
        elif product_sec_type == 'IOPT':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk may report the matched broker-reported market value for a long Dutch warrant or structured product. Short IOPT downside, payoff, issuer credit, and other product-specific risks remain unmodeled; this value is not total exposure, a loss bound, margin, or order authorization.')
        elif product_sec_type == 'CFD':
            item.risk_preview = 'conditional'
            item.notes.append('Portfolio risk may report signed contract-currency P&L sensitivity per one quote point for a uniquely matched CFD position, using IBKR’s documented 1x point value. It estimates marked gross notional only when broker-confirmed underlying metadata identifies STK, IND, FUT, or CMDTY; FX CFDs remain unmodeled because their cash-flow currency differs from contract currency. This is not total exposure, margin, freshness verification, or order authorization.')
        else:
            item.notes.append("Product-specific order execution and risk controls are not implemented.")
        if product_sec_type == "CASH":
            item.notes.append("Existing FX positions block execution while account-wide FX exposure valuation is unverified.")
        if product_sec_type in {"OPT", "FOP"}:
            item.option_greeks = "conditional"
            item.notes.append("Greeks are returned only when supplied by the broker.")
        if product_sec_type == "NEWS":
            item.generic_quote = "unsupported"
            item.generic_history = "unsupported"
            item.generic_position_pnl = "unsupported"
            item.portfolio_read = "unsupported"
            item.open_orders_read = "unsupported"
            item.paper_margin_preview = "unsupported"
            item.notes.append("NEWS is a provider-scoped catalog selector, not a position or trading instrument. Use the dedicated news provider and article tools for news data.")
        if product_sec_type == "CONTFUT":
            item.generic_quote = "unsupported"
            item.generic_position_pnl = "unsupported"
            item.notes.append("History requires an explicit continuous-future security type.")
        if product_sec_type == "BAG":
            item.generic_quote = "unsupported"
            item.generic_position_pnl = "unsupported"
            item.generic_history = "unsupported"
            item.explicit_combo_quote = "conditional"
            item.explicit_combo_history = "conditional"
            item.notes.append("BAG IDs are shared; quote identity requires explicit legs.")
            item.notes.append(
                "The explicit-leg quote may include a non-authorizing estimate for each full-leg-fill subset when "
                "all selected live top-of-book sides have sufficient size and every combo leg has one currency "
                "and common multiplier. It is a legged price estimate, not an IBKR BAG quote, freshness proof, "
                "account risk result, margin preview, or execution guarantee."
            )
        result.append(item)
    if sec_type is None:
        return ContractCapabilitiesResponse(products=result)

    candidate = sec_type.strip()
    if not _SEC_TYPE_INPUT.fullmatch(candidate):
        raise ValueError("sec_type must contain 1-24 ASCII letters or plus signs")
    normalized = candidate.upper()
    known = next((item for item in result if item.sec_type == normalized), None)
    if known is not None:
        return ContractCapabilitiesResponse(products=[known])

    if normalized == "FUT+CONTFUT":
        selector = ContractCapability(
            sec_type=normalized,
            description="Futures and continuous-futures discovery selector",
            generic_quote="unsupported",
            generic_history="unsupported",
            generic_position_pnl="unsupported",
            portfolio_read="unsupported",
            open_orders_read="unsupported",
            notes=["IBKR documents FUT+CONTFUT for contract-details discovery only; it is not itself a tradable or data contract."],
        )
        return ContractCapabilitiesResponse(products=[selector])

    # The broker API accepts a string SecType and may add or expose types that
    # are not in this curated list. Its generic Paper what-if path is conditional
    # on a unique contract and broker-confirmed LMT support; it is not product-
    # aware risk or execution approval.
    fallback = ContractCapability(
        sec_type=normalized,
        description="Unlisted broker security type",
        generic_position_pnl="unsupported",
        paper_margin_preview="experimental_paper_opt_in",
        notes=[
            "Discovery and generic conId quote, history, portfolio and open-order reads may be attempted when the broker returns a uniquely qualified contract; availability and entitlement are unverified.",
            "Paper broker what-if is conditional on a unique contract, broker-confirmed venue and LMT order type; availability is not guaranteed. Product-specific risk, position-PnL subscription and order adapters are unsupported for unlisted types.",
            "Paper and live execution remain blocked.",
        ],
    )
    return ContractCapabilitiesResponse(products=[fallback])
