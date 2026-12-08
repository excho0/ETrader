"""Normalize IB prices without confusing absent quotes with signed prices."""
import math


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and abs(number) < 1e100 else None


def generic_quote_values(ticker: object) -> dict[str, float | None]:
    result: dict[str, float | None] = {}
    for side in ('bid', 'ask', 'last'):
        price = _finite(getattr(ticker, side, None))
        size = _finite(getattr(ticker, f'{side}Size', None))
        size = size if size is not None and size > 0 else None
        # A nonpositive side needs positive size to distinguish it from an
        # unavailable quote, including IB's -1 sentinel.
        if price is not None and price <= 0 and size is None:
            price = None
        result[side] = price
        result[f'{side}_size'] = size if price is not None else None
    close = _finite(getattr(ticker, 'close', None))
    # Close has no corresponding size with which to disambiguate -1 or zero.
    result['close'] = None if close in (None, -1, 0) else close
    return result
