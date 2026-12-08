"""Temporary fail-closed gate pending independent broker-value verification.

A recent callback does not establish freshness or completeness, nor does it
reconcile account-wide FX balances. There is deliberately no runtime override.
"""
from app.core.errors import TradingValidationError

BLOCKER = ('Paper order submission is blocked until broker account values and '
           'account-wide FX exposure are independently verified')


def require_verified_account_values() -> None:
    raise TradingValidationError(BLOCKER)
