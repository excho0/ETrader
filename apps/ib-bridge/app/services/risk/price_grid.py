"""Indicative price-grid checks for an observed venue band."""
from decimal import Decimal, InvalidOperation, localcontext


def price_on_observed_grid(price: Decimal, low_edge: float, increment: float) -> bool | None:
    """Check the grid anchored at the band edge, without validating an order."""
    try:
        edge, step = Decimal(str(low_edge)), Decimal(str(increment))
        values = (price, edge, step)
        if (any(not isinstance(v, Decimal) or not v.is_finite() or len(v.as_tuple().digits) > 128
                or abs(v.adjusted()) > 100 for v in values) or step <= 0 or price < edge):
            return None
        with localcontext() as context:
            context.prec = 512
            return (price - edge) % step == 0
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None
