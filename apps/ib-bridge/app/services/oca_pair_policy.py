"""Partial, non-authorizing policy estimates for an OCA exit pair."""
import math
from dataclasses import dataclass
from decimal import Decimal, localcontext

from app.core.errors import TradingValidationError


@dataclass(frozen=True)
class OcaPairPolicyEstimate:
    base_currency: str | None
    combined_notional: float | None
    approval_may_be_required: bool | None
    blockers: list[str]


def estimate_pair_policy(*, take_profit, stop_loss, open_order_count: int, position_if_both: Decimal, profile):
    """Compare observed estimates, not guaranteed execution prices or complete pair risk."""
    if not isinstance(open_order_count, int) or isinstance(open_order_count, bool) or open_order_count < 0:
        raise TradingValidationError('OCA preview open-order count is invalid')
    blockers = []
    if any(leg.policy_decision not in {'allowed', 'allowed_with_approval'} or not leg.allowed for leg in (take_profit, stop_loss)):
        blockers.append('At least one individual leg is blocked by its guardrails')
    if position_if_both < 0:
        blockers.append('Both legs and observed pending sells could open a short position')
    if open_order_count + 2 > profile.max_open_orders_per_symbol:
        blockers.append('Both legs and observed open orders exceed the per-symbol order count limit')
    currencies = (take_profit.base_currency, stop_loss.base_currency)
    values = (take_profit.estimated_notional_base, stop_loss.estimated_notional_base)
    currency = currencies[0]
    usable_currency = (isinstance(currency, str) and len(currency) == 3 and currency.isascii()
                       and currency.isalpha() and currency.isupper() and currencies[1] == currency)
    usable_values = all(isinstance(value, (int, float)) and not isinstance(value, bool)
                        and math.isfinite(value) and value > 0 for value in values)
    approval_known = profile.require_approval_for_all or any(leg.approval_required or leg.policy_decision == 'allowed_with_approval' for leg in (take_profit, stop_loss))
    if not usable_currency or not usable_values:
        blockers.append('Combined notional estimate is unavailable or has inconsistent base currency')
        return OcaPairPolicyEstimate(None, None, True if approval_known else None, blockers)
    with localcontext() as context:
        context.prec = 1600
        # Each leg may use different observations. Twice the larger of the two
        # estimates avoids netting them; neither observation bounds future fills.
        total = max(Decimal.from_float(float(value)) for value in values) * 2
    combined = float(total)
    if not math.isfinite(combined):
        raise TradingValidationError('Combined OCA notional estimate exceeds supported range')
    if total > Decimal.from_float(profile.max_trade_notional):
        blockers.append('Combined estimate exceeds the configured per-trade notional limit')
    approval_required = approval_known or total >= Decimal.from_float(profile.approval_trade_notional)
    return OcaPairPolicyEstimate(currency, combined, approval_required, blockers)
