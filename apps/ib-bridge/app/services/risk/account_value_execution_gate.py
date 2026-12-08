"""Fail closed until independent account-value and FX verification exists."""
from app.core.errors import TradingValidationError

BLOCKER = ("Order submission is blocked until broker account values and "
           "account-wide FX exposure are independently verified")


def require_verified_account_values() -> None:
    raise TradingValidationError(BLOCKER)
