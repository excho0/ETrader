"""Indicative cash exposure from explicit account rows and separately observed FX quotes.

This calculation cannot establish account-wide coverage or broker value freshness.
"""
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
import math
import re

from ib_async import AccountValue

from app.core.errors import TradingValidationError
from app.services.risk.fx_quote_observation import FxQuoteObservation


@dataclass(frozen=True)
class CashExposure:
    base_currency: str
    gross_absolute_base: Decimal
    signed_base: Decimal
    currency_count: int
    authorizes_execution: bool = field(default=False, init=False)
    completeness_verified: bool = field(default=False, init=False)
    broker_freshness_verified: bool = field(default=False, init=False)


def _currency(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Z]{3}', value) or value == 'BASE':
        raise TradingValidationError('Invalid cash currency')
    return value


def _valid_price(value: object) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value) and 0 < value < 1e100
    except OverflowError:
        return False


def estimate_cash_exposure(rows: tuple[AccountValue, ...], quotes: dict[str, FxQuoteObservation], *,
                           account: str, base_currency: str, generation: int,
                           max_age_seconds: float, now: datetime) -> CashExposure:
    """Use only selected-account CashBalance rows, never aggregate or duplicate representations."""
    base = _currency(base_currency)
    if (not isinstance(account, str) or not account.startswith('DU') or account != account.strip()
            or type(generation) is not int or generation <= 0 or len(rows) > 2048
            or type(max_age_seconds) not in (int, float) or not 0 < max_age_seconds <= 300
            or not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None):
        raise TradingValidationError('Invalid cash exposure context')
    balances = {}
    for row in rows:
        if not isinstance(row, AccountValue) or row.account != account or row.modelCode != '':
            raise TradingValidationError('Cash observation account or model is ambiguous')
        # IBKR can prefix ledger keys when account-level and currency-ledger
        # values are both requested. Treat both representations as the same
        # balance identity so they cannot be counted twice.
        if row.tag not in ('CashBalance', '$LEDGER-CashBalance') or row.currency == 'BASE':
            continue
        currency = _currency(row.currency)
        if currency in balances:
            raise TradingValidationError('Duplicate cash balance')
        if not isinstance(row.value, str) or len(row.value) > 64 or not re.fullmatch(
                r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)', row.value):
            raise TradingValidationError('Invalid cash balance')
        try:
            amount = Decimal(row.value)
        except InvalidOperation:
            raise TradingValidationError('Invalid cash balance') from None
        balances[currency] = amount
    if not balances or set(quotes) - (set(balances) - {base}):
        raise TradingValidationError('Cash balances or quote scope are incomplete')
    gross = signed = Decimal(0)
    with localcontext() as ctx:
        ctx.prec = 80
        for currency, amount in balances.items():
            rate = signed_rate = Decimal(1)
            if currency != base and amount != 0:
                quote = quotes.get(currency)
                if (not isinstance(quote, FxQuoteObservation) or quote.account != account
                        or quote.session_generation != generation or quote.from_currency != currency
                        or quote.to_currency != base or quote.exchange != 'IDEALPRO'
                        or type(quote.con_id) is not int or quote.con_id <= 0
                        or type(quote.inverse) is not bool
                        or (quote.contract_base, quote.contract_quote) != (
                            (base, currency) if quote.inverse else (currency, base))
                        or not all(_valid_price(v) for v in (quote.bid, quote.ask)) or quote.bid > quote.ask):
                    raise TradingValidationError('Invalid cash conversion quote')
                for stamp in (quote.bid_received_at, quote.ask_received_at):
                    if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
                        raise TradingValidationError('Invalid cash quote time')
                    age = (now.astimezone(UTC) - stamp.astimezone(UTC)).total_seconds()
                    if not 0 <= age <= max_age_seconds:
                        raise TradingValidationError('Stale cash conversion quote')
                # Conservative magnitude for liabilities as well as assets.
                bid, ask = Decimal(str(quote.bid)), Decimal(str(quote.ask))
                rate = Decimal(1) / bid if quote.inverse else ask
                # Signed liquidation uses the side received for an asset and
                # the side paid to cover a liability.
                signed_rate = ((Decimal(1) / ask if amount > 0 else Decimal(1) / bid)
                               if quote.inverse else (bid if amount > 0 else ask))
            signed += amount * signed_rate
            gross += abs(amount * rate)
    return CashExposure(base, gross, signed, len(balances))


def estimate_observed_cash_exposure(observation, quotes: dict[str, FxQuoteObservation], *,
                                    account: str, base_currency: str, generation: int,
                                    max_age_seconds: float, now: datetime) -> CashExposure:
    """Bind an indicative calculation to a completed account-scoped Paper observation.

    End markers and local receipt times do not establish broker value freshness.
    """
    from app.services.account_multi_observer import AccountMultiObservation

    if (not isinstance(observation, AccountMultiObservation) or observation.account != account
            or type(generation) is not int or generation <= 0
            or type(observation.session_generation) is not int or observation.session_generation != generation
            or observation.end_marker_seen is not True or observation.ledger_only is not True
            or type(observation.request_id) is not int or observation.request_id < 0
            or not isinstance(observation.observer_session_id, str)
            or not re.fullmatch(r'[0-9a-f]{32}', observation.observer_session_id)):
        raise TradingValidationError('Cash observation identity or completion is invalid')
    stamp = observation.observed_at
    if (not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None
            or not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None
            or type(max_age_seconds) not in (int, float) or not 0 < max_age_seconds <= 300):
        raise TradingValidationError('Cash observation time is invalid')
    age = (now.astimezone(UTC) - stamp.astimezone(UTC)).total_seconds()
    if not 0 <= age <= max_age_seconds:
        raise TradingValidationError('Cash observation is stale or in the future')
    return estimate_cash_exposure(observation.rows, quotes, account=account, base_currency=base_currency,
                                  generation=generation, max_age_seconds=max_age_seconds, now=now)
