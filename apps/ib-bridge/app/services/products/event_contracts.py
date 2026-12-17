"""Conservative product context for IBKR event contracts."""
from __future__ import annotations

from typing import Any

from app.models.trading import EventContractQuoteContext
from app.core.event_contracts import is_event_contract


_CME_EVENT_EXCHANGES = frozenset({"CBOT", "CME", "COMEX", "NYMEX"})


def quote_context(contract: Any, details: Any) -> EventContractQuoteContext | None:
    """Describe documented event terms only after broker contract classification.

    ForecastEx event contracts are OPT on FORECASTX. CME event contracts are
    FOP, and many have an EC-prefixed trading class. IBKR's eventContract fields
    provide an additional signal. Unknown event issuers are marked UNKNOWN and
    receive no payout estimate.
    """
    sec_type = str(getattr(contract, "secType", "") or "").strip().upper()
    exchange = str(getattr(contract, "exchange", "") or "").strip().upper()
    is_forecastx = sec_type == "OPT" and exchange == "FORECASTX"
    is_cme = sec_type in {"FOP", "EC"} and exchange in _CME_EVENT_EXCHANGES
    if not is_event_contract(contract, details):
        return None

    if is_forecastx:
        issuer = "FORECASTX"
        payout = 1.0
        sell_reduction_method = "buy_opposite_contract"
        bid_ask_semantics = "highest_bid_and_buy_yes_ask"
    elif is_cme:
        issuer = "CME"
        payout = 100.0
        sell_reduction_method = "reduce_existing_only"
        bid_ask_semantics = "cme_option_style"
    else:
        issuer = "UNKNOWN"
        payout = None
        sell_reduction_method = "unknown"
        bid_ask_semantics = "raw_broker_fields"

    right = str(getattr(contract, "right", "") or "").strip().upper()
    outcome = "YES" if right == "C" else "NO" if right == "P" else None
    return EventContractQuoteContext(
        issuer=issuer,
        outcome=outcome,
        payout_at_expiry_if_in_the_money=payout,
        payout_currency="USD" if payout is not None else None,
        bid_ask_semantics=bid_ask_semantics,
        sell_reduction_method=sell_reduction_method,
        execution_enabled=False,
    )
