"""Partial, non-authorizing policy estimates for an OCA exit pair."""
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, ROUND_CEILING, localcontext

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


@dataclass(frozen=True)
class OcaPairExposureEstimate:
    position_base: float | None
    concentration_percent: float | None
    gross_proxy_base: float | None
    blockers: list[str]


def estimate_pair_exposure(*, take_profit, stop_loss, pair, exposure, account_risk, quantity, position_if_both, profile,
                           max_observation_age_seconds):
    """Calculate partial position and gross proxies from observed, non-atomic inputs."""
    def finite_number(value):
        try:
            return type(value) in (int, float) and math.isfinite(value)
        except OverflowError:
            return False

    if (not finite_number(max_observation_age_seconds) or max_observation_age_seconds <= 0
            or not finite_number(quantity) or quantity <= 0
            or not isinstance(position_if_both, Decimal) or not position_if_both.is_finite()
            or not finite_number(exposure.current_position)):
        return OcaPairExposureEstimate(None, None, None, ['Pair exposure inputs are invalid'])

    blockers = []
    position_base = concentration = gross = None
    currency = pair.base_currency
    observed = account_risk.summary_observed_at
    if (not currency or account_risk.account != take_profit.account or account_risk.base_currency != currency
            or account_risk.summary_source != 'request_scoped' or not isinstance(observed, datetime)
            or observed.tzinfo is None or observed.utcoffset() is None):
        return OcaPairExposureEstimate(None, None, None, ['Pair exposure account or base-currency observation is unavailable'])
    age = (datetime.now(UTC) - observed.astimezone(UTC)).total_seconds()
    if not math.isfinite(age) or age < 0 or age > max_observation_age_seconds:
        return OcaPairExposureEstimate(None, None, None, ['Local account observation time is stale or in the future'])
    counts = (exposure.open_order_count, exposure.open_orders_without_known_price,
              exposure.unmodeled_position_count, exposure.other_open_order_count, exposure.other_open_orders_unvalued)
    if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in counts):
        return OcaPairExposureEstimate(None, None, None, ['Pair exposure counts are invalid'])
    buy, sell = exposure.open_buy_quantity, exposure.open_sell_quantity
    if (not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0 for v in (buy, sell))
            or (exposure.open_order_count == 0) != (buy + sell == 0)):
        return OcaPairExposureEstimate(None, None, None, ['Pair pending quantities are unavailable or inconsistent'])
    amounts = (take_profit.estimated_notional_base, stop_loss.estimated_notional_base)
    if (pair.combined_notional is None or not all(v is not None and math.isfinite(v) and v > 0 for v in amounts)
            or exposure.open_orders_without_known_price):
        return OcaPairExposureEstimate(None, None, None, ['Pair position and pending-order valuation is unavailable'])
    with localcontext() as context:
        context.prec = 1600
        context.rounding = ROUND_CEILING
        q = Decimal.from_float(quantity)
        unit = max(Decimal.from_float(v) for v in amounts) / q
        if exposure.open_order_count:
            price = exposure.highest_known_open_order_price
            rates = (take_profit.exchange_rate_to_base, stop_loss.exchange_rate_to_base)
            if (price is None or not math.isfinite(price) or price <= 0
                    or not all(v is not None and math.isfinite(v) and v > 0 for v in rates)):
                return OcaPairExposureEstimate(None, None, None, ['Pending-order price or conversion rate is unavailable'])
            unit = max(unit, Decimal.from_float(price) * max(Decimal.from_float(v) for v in rates))
        current = Decimal.from_float(exposure.current_position)
        maximum_units = max(abs(current + Decimal.from_float(buy)), abs(position_if_both))
        position_decimal = maximum_units * unit
        position_base = float(position_decimal)
        if not math.isfinite(position_base):
            return OcaPairExposureEstimate(None, None, None, ['Pair position estimate exceeds supported range'])
        if position_decimal > Decimal.from_float(profile.max_position_notional):
            blockers.append('Pair position estimate exceeds the configured position notional limit')
        net = account_risk.net_liquidation
        if net is None or not math.isfinite(net) or net <= 0:
            blockers.append('Pair concentration is unavailable without positive net liquidation')
        else:
            concentration_decimal = position_decimal / Decimal.from_float(net) * 100
            concentration = float(concentration_decimal)
            if not math.isfinite(concentration):
                concentration = None
                blockers.append('Pair concentration exceeds supported range')
            elif concentration_decimal > Decimal.from_float(profile.max_symbol_concentration_pct):
                blockers.append('Pair concentration estimate exceeds the configured concentration limit')
        gross_value = account_risk.gross_position_value
        other = exposure.other_open_order_estimated_base_notional
        if (gross_value is None or not math.isfinite(gross_value) or gross_value < 0
                or not math.isfinite(other) or other < 0 or exposure.unmodeled_position_count
                or exposure.other_open_orders_unvalued
                or (exposure.other_open_order_count and (exposure.other_open_order_base_currency != currency or other <= 0))
                or (not exposure.other_open_order_count and other != 0)):
            blockers.append('Pair gross exposure proxy is unavailable or contains unmodeled exposure')
        else:
            leg_notional = max(Decimal.from_float(v) for v in amounts) * 2
            pending = (Decimal.from_float(buy) + Decimal.from_float(sell)) * unit
            gross_decimal = Decimal.from_float(gross_value) + pending + Decimal.from_float(other) + leg_notional
            gross = float(gross_decimal)
            if not math.isfinite(gross):
                gross = None
                blockers.append('Pair gross exposure proxy exceeds supported range')
            elif gross_decimal > Decimal.from_float(profile.max_daily_new_exposure):
                blockers.append('Pair gross exposure proxy exceeds the configured gross proxy limit')
    return OcaPairExposureEstimate(position_base, concentration, gross, blockers)
