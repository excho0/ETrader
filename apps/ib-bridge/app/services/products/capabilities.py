"""Software path inventory, not broker entitlement or trading advice."""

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
        if sec_type in {"STK", "CASH"}:
            item.guarded_execution = "conditional"
            item.notes.append("Existing stock/forex execution has separate policy and account-mode restrictions.")
        else:
            item.notes.append("Product-specific order execution and risk controls are not implemented.")
        if sec_type in {"OPT", "FOP"}:
            item.option_greeks = "conditional"
            item.notes.append("Greeks are returned only if supplied by IBKR during the quote request.")
        if sec_type == "CONTFUT":
            item.generic_quote = "unsupported"
            item.generic_position_pnl = "unsupported"
            item.broker_margin_preview = "unsupported"
            item.notes.append("History requires an explicit continuous-future security type.")
        if sec_type == "BAG":
            item.generic_quote = "unsupported"
            item.generic_position_pnl = "unsupported"
            item.generic_history = "unsupported"
            item.explicit_combo_quote = "conditional"
            item.explicit_combo_history = "conditional"
            item.broker_margin_preview = "unsupported"
            item.notes.append("Read-only combo quote and history require explicit legs; availability is broker-dependent. BAG contract IDs are shared and leg-aware execution risk remains incomplete.")
        if sec_type in {"IND", "NEWS"}:
            item.broker_margin_preview = "unsupported"
        result.append(item)
    return ContractCapabilitiesResponse(products=result)
