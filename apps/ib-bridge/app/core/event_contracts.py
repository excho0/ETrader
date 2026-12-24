"""Canonical TWS security types and classification for IBKR event contracts."""
from __future__ import annotations

from typing import Any

FORECASTX_EVENT_EXCHANGES = frozenset({"FORECASTX", "KALSHI"})
CME_EVENT_EXCHANGES = frozenset({"CBOT", "CME", "COMEX", "NYMEX"})
EVENT_CONTRACT_ALIASES = frozenset({"EVENT", "EC"})


def canonical_event_sec_type(alias: str, exchange: str) -> str | None:
    """Map SDK discovery aliases to the TWS option type for the listing venue."""
    alias = alias.strip().upper()
    exchange = exchange.strip().upper()
    if alias == "EVENT":
        if exchange in FORECASTX_EVENT_EXCHANGES:
            return "OPT"
        if exchange in CME_EVENT_EXCHANGES:
            return "FOP"
    elif alias == "EC" and exchange in CME_EVENT_EXCHANGES:
        return "FOP"
    return None


def is_event_contract(contract: Any, details: Any = None) -> bool:
    """Recognize event instruments from canonical TWS fields and broker metadata."""
    sec_type = str(getattr(contract, "secType", "") or "").strip().upper()
    exchange = str(getattr(contract, "exchange", "") or "").strip().upper()
    trading_class = str(getattr(contract, "tradingClass", "") or "").strip().upper()
    event_fields = (
        getattr(details, "eventContract1", None),
        getattr(details, "eventContractDescription1", None),
        getattr(details, "eventContractDescription2", None),
    )
    has_event_metadata = any(isinstance(value, str) and value.strip() for value in event_fields)
    forecastx_or_kalshi = sec_type == "OPT" and exchange in FORECASTX_EVENT_EXCHANGES
    cme_event = (sec_type in {"FOP", "EC"} and exchange in CME_EVENT_EXCHANGES
                 and (trading_class.startswith("EC") or has_event_metadata))
    return forecastx_or_kalshi or cme_event or has_event_metadata
