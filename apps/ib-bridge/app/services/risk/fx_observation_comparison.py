"""Compare two local Paper observations; agreement never authorizes execution."""
from dataclasses import dataclass
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from ib_async import AccountValue
import math

from app.core.errors import TradingValidationError
from app.services.account_multi_observer import AccountMultiObservation, MAX_ROWS

# Keep IBKR's optional per-currency ledger prefix as part of row identity.
# Since TWS API 10.46, IBKR can prefix per-currency keys with `$LEDGER-` so
# they remain distinguishable from account-level values with the same key.
TAGS = (
    'CashBalance', 'TotalCashBalance', 'ExchangeRate',
    '$LEDGER-CashBalance', '$LEDGER-TotalCashBalance', '$LEDGER-ExchangeRate',
)


@dataclass(frozen=True)
class FxObservationComparison:
    # Tags and counts only: no account, currency, balance or exchange-rate values.
    counts: dict[str, dict[str, int]]
    ledger_account_ready_key_seen: bool
    full_account_ready_key_seen: bool
    ledger_end_marker_seen: bool = False
    full_end_marker_seen: bool = False
    completeness_verified: bool = False
    broker_value_freshness_verified: bool = False
    independently_corroborated: bool = False
    authorizes_execution: bool = False


def _entries(rows: tuple[AccountValue, ...], account: str) -> dict[tuple[str, str], list[Decimal]]:
    if len(rows) > MAX_ROWS:
        raise TradingValidationError('FX account observation exceeds the row limit')
    entries: dict[tuple[str, str], list[Decimal]] = {}
    for row in rows:
        if not isinstance(row, AccountValue):
            raise TradingValidationError('FX account observation has invalid row data')
        if row.account != account or row.modelCode != '':
            raise TradingValidationError('FX account observation has mismatched account or model')
        if row.tag not in TAGS or row.currency in ('', 'BASE'):
            continue
        currency = row.currency
        if (not isinstance(currency, str) or len(currency) != 3 or not currency.isascii()
                or not currency.isalpha() or currency != currency.upper()):
            raise TradingValidationError('FX account observation has invalid currency identity')
        value = row.value
        if (not isinstance(value, str) or not value.isascii() or not value or len(value) > 128
                or not re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', value)):
            raise TradingValidationError('FX account observation has invalid numeric data')
        try:
            amount = Decimal(value)
        except (InvalidOperation, ValueError):
            raise TradingValidationError('FX account observation has invalid numeric data') from None
        # Decimal accepts enormous exponents even in short strings. Bound the
        # representation before comparing or retaining broker-supplied values.
        if (not amount.is_finite() or abs(amount.as_tuple().exponent) > 128
                or (amount and abs(amount.adjusted()) > 128)
                or (row.tag in {'ExchangeRate', '$LEDGER-ExchangeRate'} and amount <= 0)):
            raise TradingValidationError('FX account observation has invalid numeric data')
        entries.setdefault((row.tag, currency), []).append(amount)
    return entries


def compare_fx_observations(ledger: AccountMultiObservation, full: AccountMultiObservation, *, account: str,
                            session_generation: int, max_age_seconds: float,
                            max_separation_seconds: float) -> FxObservationComparison:
    """Compare exact same-tag/currency values; never infer coverage or freshness.

    The requests are sequential, not atomic, and are not independent sources.
    Identical duplicate callbacks are ambiguous rather than silently collapsed.
    """
    if (not isinstance(account, str) or not account.startswith('DU') or account != account.strip()
            or not isinstance(session_generation, int) or isinstance(session_generation, bool) or session_generation <= 0
            or ledger.account != account or full.account != account or ledger.session_generation != session_generation
            or full.session_generation != session_generation
            or not isinstance(ledger.observer_session_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", ledger.observer_session_id)
            or full.observer_session_id != ledger.observer_session_id
            or ledger.ledger_only is not True or full.ledger_only is not False
            or ledger.end_marker_seen is not True or full.end_marker_seen is not True
            or type(ledger.request_id) is not int or type(full.request_id) is not int
            or ledger.request_id < 0 or full.request_id < 0 or ledger.request_id == full.request_id):
        raise TradingValidationError('FX account observations have ambiguous identity, mode, session, or completion')
    try:
        invalid_limits = (not isinstance(max_age_seconds, (int, float)) or isinstance(max_age_seconds, bool)
                          or not isinstance(max_separation_seconds, (int, float)) or isinstance(max_separation_seconds, bool)
                          or not math.isfinite(max_age_seconds) or not math.isfinite(max_separation_seconds)
                          or max_age_seconds <= 0 or max_separation_seconds <= 0)
    except (OverflowError, TypeError):
        invalid_limits = True
    if invalid_limits:
        raise TradingValidationError('FX observation time limits are invalid')
    stamps = (ledger.observed_at, full.observed_at)
    if any(not isinstance(t, datetime) or t.tzinfo is None or t.utcoffset() is None for t in stamps):
        raise TradingValidationError('FX account observation time is invalid')
    try:
        now = datetime.now(UTC)
        first, second = (t.astimezone(UTC) for t in stamps)
        ages = ((now - first).total_seconds(), (now - second).total_seconds())
        separation = (second - first).total_seconds()
    except (ValueError, OverflowError):
        raise TradingValidationError('FX account observation time is invalid') from None
    if (any(not math.isfinite(age) or age < 0 or age > max_age_seconds for age in ages)
            or not math.isfinite(separation) or separation < 0 or separation > max_separation_seconds):
        raise TradingValidationError('FX account observations are stale, reversed, or too far apart')
    counts = compare_account_value_rows(ledger.rows, account, full.rows, account)
    return FxObservationComparison(counts=counts, ledger_account_ready_key_seen=ledger.account_ready_key_seen,
                                   full_account_ready_key_seen=full.account_ready_key_seen,
                                   ledger_end_marker_seen=ledger.end_marker_seen,
                                   full_end_marker_seen=full.end_marker_seen)


def compare_account_value_rows(left_rows: tuple[AccountValue, ...], left_account: str,
                               right_rows: tuple[AccountValue, ...], right_account: str) -> dict[str, dict[str, int]]:
    """Compare same-tag/currency rows, without asserting ownership or authorizing execution."""
    left, right = _entries(left_rows, left_account), _entries(right_rows, right_account)
    counts = {tag: {'matched': 0, 'different': 0, 'ledger_only': 0, 'full_only': 0, 'ambiguous': 0}
              for tag in TAGS}
    for key in left.keys() | right.keys():
        a, b = left.get(key, []), right.get(key, [])
        if len(a) > 1 or len(b) > 1:
            category = 'ambiguous'
        elif not a:
            category = 'full_only'
        elif not b:
            category = 'ledger_only'
        elif a[0] == b[0]:
            category = 'matched'
        else:
            category = 'different'
        counts[key[0]][category] += 1
    return counts
