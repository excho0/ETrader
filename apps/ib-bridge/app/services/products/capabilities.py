"""Inventory of software paths in this build; never a broker permission check."""
from app.models.trading import ContractCapabilitiesResponse, ContractCapability


def contract_capabilities() -> ContractCapabilitiesResponse:
    products = [
        ('STK', 'Stock or ETF'), ('CASH', 'Foreign exchange'), ('OPT', 'Option'),
        ('FUT', 'Future'), ('FOP', 'Future option'), ('CONTFUT', 'Continuous future'),
        ('IND', 'Index'), ('CFD', 'CFD'), ('BOND', 'Bond'), ('CMDTY', 'Commodity'),
        ('FUND', 'Mutual fund'), ('WAR', 'Warrant'), ('IOPT', 'Structured option'),
        ('BAG', 'Combination'), ('CRYPTO', 'Cryptocurrency'), ('NEWS', 'News contract'),
        ('EVENT', 'Event contract'), ('EC', 'Event contract'),
    ]
    result = []
    for sec_type, description in products:
        item = ContractCapability(sec_type=sec_type, description=description)
        if sec_type in {'STK', 'CASH'}:
            item.risk_preview = 'estimate_only'
            item.paper_order_adapter = 'conditional'
            item.guarded_paper_execution = 'blocked'
            item.notes.append('Stock and FX Paper order adapters exist, but submission is currently hard-blocked until account values and account-wide FX exposure are independently verified; this build has no runtime override.')
            item.notes.append('Risk preview is incomplete and is not execution approval.')
        else:
            item.notes.append('Product-specific execution risk controls are not implemented.')
        if sec_type in {'OPT', 'FOP'}:
            item.option_greeks = 'conditional'
            item.notes.append('Greeks are available only when supplied by the broker.')
        if sec_type == 'CONTFUT':
            item.generic_quote = 'unsupported'
            item.generic_position_pnl = 'unsupported'
            item.notes.append('History requires an explicit continuous-future security type.')
        if sec_type == 'BAG':
            item.generic_quote = item.generic_history = item.generic_position_pnl = 'unsupported'
            item.explicit_combo_quote = 'conditional'
            item.explicit_combo_history = 'conditional'
            item.notes.append('Shared BAG identifiers require explicit combination legs for quotes and history.')
        result.append(item)
    return ContractCapabilitiesResponse(products=result)
