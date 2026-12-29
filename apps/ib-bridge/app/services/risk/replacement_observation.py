"""Non-authorizing observations of simple broker order changes."""
import math
from decimal import Decimal

from app.core.errors import TradingValidationError
from app.models.trading import OrderReplaceRequest, ReplacementObservation


def _simple_order(order) -> bool:
    """Only observe order features represented by the replacement preview."""
    # Linked, conditional, routed-algorithm and special-session orders need
    # separate semantics. IB unset numeric values are accepted only where
    # explicitly listed as normal defaults.
    empty_fields = (
        "ocaGroup", "goodAfterTime", "goodTillDate", "activeStartTime", "activeStopTime",
        "algoStrategy", "hedgeType", "faGroup", "faMethod", "faPercentage",
        "adjustedOrderType", "autoCancelDate", "modelCode", "cashQty",
    )
    if any(getattr(order, name, None) not in (None, "", 0) for name in empty_fields):
        return False
    zero_fields = ("parentId", "parentPermId", "ocaType", "triggerMethod")
    if any(type(getattr(order, name, 0)) is not int or getattr(order, name, 0) != 0
           for name in zero_fields):
        return False
    flags = ("outsideRth", "hidden", "allOrNone", "blockOrder", "sweepToFill",
             "whatIf", "deactivate", "includeOvernight", "includeEarly", "notHeld",
             "randomizePrice", "randomizeSize", "conditionsCancelOrder")
    if any(getattr(order, name, False) is not False for name in flags):
        return False
    lists = ("conditions", "algoParams", "smartComboRoutingParams", "orderComboLegs",
             "orderMiscOptions")
    return all(getattr(order, name, None) in (None, []) for name in lists)


def observe_replacement(trades: list, account: str, client_id: int, request: OrderReplaceRequest) -> ReplacementObservation:
    if not request.order_id.isascii() or not request.order_id.isdecimal():
        raise TradingValidationError("Order ID must be numeric")
    matches = [t for t in trades if str(getattr(t.order, "orderId", "")) == request.order_id
               and getattr(t.order, "account", None) == account
               and getattr(t.order, "clientId", None) == client_id]
    if len(matches) != 1:
        raise TradingValidationError("A unique account and client scoped open order is required")
    trade = matches[0]
    order, contract, status = trade.order, trade.contract, trade.orderStatus
    def number(value):
        if type(value) not in (int, float, Decimal):
            return None
        try:
            converted = float(value)
        except (ValueError, OverflowError):
            return None
        return converted if math.isfinite(converted) and 0 <= converted < 1e100 else None

    def positive(value):
        parsed = number(value)
        return parsed is not None and parsed > 0

    def nonnegative(value):
        return number(value) is not None
    if (not _simple_order(order)
        or type(getattr(order, "permId", None)) is not int or order.permId <= 0
        or type(getattr(contract, "conId", None)) is not int or contract.conId <= 0
        or getattr(contract, "secType", "") != "STK"
        or getattr(order, "action", "") not in {"BUY", "SELL"}
        or getattr(order, "orderType", "") not in {"LMT", "STP"}
        or getattr(order, "tif", "") not in {"DAY", "GTC"}
        or getattr(status, "status", "") not in {"Submitted", "PreSubmitted"}
        or not positive(getattr(order, "totalQuantity", None))
        or not nonnegative(getattr(status, "filled", None))
        or not nonnegative(getattr(status, "remaining", None))):
        raise TradingValidationError("Order identity, type or fill state is not supported for observation")
    for name, expected in (("orderId", order.orderId), ("clientId", client_id), ("permId", order.permId)):
        if getattr(status, name, None) != expected:
            raise TradingValidationError("Broker order status identity does not match the order")
    total, filled, remaining = number(order.totalQuantity), number(status.filled), number(status.remaining)
    if not math.isclose(total, filled + remaining, rel_tol=1e-9, abs_tol=1e-9) or remaining <= 0:
        raise TradingValidationError("Broker fill quantities are inconsistent or no quantity remains")
    is_limit = order.orderType == "LMT"
    price = getattr(order, "lmtPrice" if is_limit else "auxPrice", None)
    if not positive(price) or (is_limit and request.stop_price is not None) or (not is_limit and request.limit_price is not None):
        raise TradingValidationError("Price is unavailable or change does not match order type")
    price = number(price)
    proposed_total = request.quantity if request.quantity is not None else total
    if proposed_total <= filled:
        raise TradingValidationError("Proposed quantity must exceed already filled quantity")
    proposed_price = (request.limit_price if is_limit else request.stop_price) or price
    # Compare the unfilled quantities only. Stop prices are triggers and neither
    # price guarantees a fill. These products are not base-currency exposure.
    if number(proposed_total) is None or number(proposed_price) is None:
        raise TradingValidationError("Proposed quantity or price exceeds supported range")
    original_product = (Decimal(str(total)) - Decimal(str(filled))) * Decimal(str(price))
    proposed_product = (Decimal(str(proposed_total)) - Decimal(str(filled))) * Decimal(str(proposed_price))
    original_value, proposed_value = float(original_product), float(proposed_product)
    if not math.isfinite(original_value) or not math.isfinite(proposed_value):
        raise TradingValidationError("Remaining price-quantity estimate exceeds supported range")
    return ReplacementObservation(account=account, client_id=client_id, order_id=request.order_id,
        perm_id=order.permId, contract_id=contract.conId, action=order.action, order_type=order.orderType,
        observed_status=status.status, filled=filled, remaining=remaining, original_quantity=total,
        proposed_quantity=proposed_total, original_price=price, proposed_price=proposed_price,
        original_time_in_force=order.tif, proposed_time_in_force=request.time_in_force or order.tif,
        quantity_increased=proposed_total > total,
        original_remaining_price_quantity=original_value,
        proposed_remaining_price_quantity=proposed_value,
        remaining_price_quantity_increased=proposed_product > original_product)
