"""Temporary fail-closed boundary until pair-aware OCA risk is implemented."""
from app.core.errors import TradingValidationError


def require_verified_oca_controls() -> None:
    raise TradingValidationError(
        "OCA submission is blocked until pair-aware risk, approval and recovery controls are verified; "
        "manage existing broker orders through TWS or Gateway"
    )
