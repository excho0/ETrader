"""Software path inventory; this does not assert broker entitlements."""
from app.models.trading import ContractCapabilitiesResponse, ContractCapability


def contract_capabilities() -> ContractCapabilitiesResponse:
    products = [
        ("STK", "Stock or ETF"), ("CASH", "Foreign exchange"),
        ("OPT", "Option"), ("FUT", "Future"), ("FOP", "Future option"),
        ("CONTFUT", "Continuous future"), ("IND", "Index"), ("CFD", "CFD"),
        ("BOND", "Bond"), ("CMDTY", "Commodity"), ("FUND", "Mutual fund"),
        ("WAR", "Warrant"), ("IOPT", "Warrant or structured option"),
        ("BAG", "Combination"), ("CRYPTO", "Cryptocurrency"),
        ("NEWS", "News contract"), ("EVENT", "Event contract"), ("EC", "Event contract"),
    ]
    result = []
    for sec_type, description in products:
        item = ContractCapability(sec_type=sec_type, description=description)
        if sec_type in {"STK", "CASH", "OPT", "FUT", "FOP", "CFD", "BOND", "CMDTY", "FUND", "WAR", "IOPT", "CRYPTO"}:
            item.paper_margin_preview = "experimental_paper_opt_in"
            item.notes.append("Paper-only what-if requires explicit opt-in and broker support; real execution remains separately controlled.")
        if sec_type in {'STK', 'CASH'}:
            item.risk_preview = 'estimate_only'
            item.paper_order_adapter = 'conditional'
            item.guarded_paper_execution = 'blocked'
            item.notes.append('Stock and FX Paper order adapters exist, but submission is currently hard-blocked until account values and account-wide FX exposure are independently verified; this build has no runtime override.')
            item.notes.append('Risk preview is incomplete and is not execution approval.')
        else:
            item.notes.append("Product-specific order execution and risk controls are not implemented.")
        if sec_type == "CASH":
            item.notes.append("Existing FX positions block execution while account-wide FX exposure valuation is unverified.")
        if sec_type in {"OPT", "FOP"}:
            item.option_greeks = "conditional"
            item.notes.append("Greeks are returned only when supplied by the broker.")
        if sec_type == "CONTFUT":
            item.generic_quote = "unsupported"
            item.generic_position_pnl = "unsupported"
            item.notes.append("History requires an explicit continuous-future security type.")
        if sec_type == "BAG":
            item.generic_quote = "unsupported"
            item.generic_position_pnl = "unsupported"
            item.generic_history = "unsupported"
            item.explicit_combo_quote = "conditional"
            item.explicit_combo_history = "conditional"
            item.notes.append("BAG IDs are shared; quote identity requires explicit legs.")
        result.append(item)
    return ContractCapabilitiesResponse(products=result)
