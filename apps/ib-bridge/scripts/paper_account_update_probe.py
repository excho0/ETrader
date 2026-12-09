"""Redacted Paper probe for IBKR's account-update time callback.

The probe uses a separate, explicitly identified read-only API connection and
does not place orders. It reports callback metadata only; the broker timestamp
is not interpreted as proof of freshness, completeness, or execution safety.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from datetime import UTC, datetime

from ib_async import IB, StartupFetchNONE

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.ib_client import IBGatewayClient

MAX_ACCOUNT_VALUE_ROWS = 2048
MAX_PORTFOLIO_ROWS = 2048
_TIME_OF_DAY = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")
_DATE_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?$")


def _validate_settings(settings: Settings, observer_id: str | None, primary_id: str | None) -> int:
    if (not observer_id or not re.fullmatch(r"[1-9][0-9]{0,8}", observer_id)
            or not primary_id or not re.fullmatch(r"[1-9][0-9]{0,8}", primary_id)
            or settings.ib_client_id != int(primary_id) or int(observer_id) == int(primary_id)):
        raise TradingValidationError("Distinct explicit primary and account-observer client IDs are required")
    if (settings.ib_target_mode != "paper" or not settings.ib_read_only or settings.allow_paper_orders
            or settings.allow_live_orders or settings.enable_paper_margin_preview):
        raise TradingValidationError("Paper target, read-only mode and disabled submission/preview are required")
    if not settings.ib_paper_account:
        raise TradingValidationError("An explicit Paper account is required for this diagnostic")
    return int(observer_id)


def _timestamp_shape(value: str | None) -> str:
    if not isinstance(value, str):
        return "missing"
    if _TIME_OF_DAY.fullmatch(value):
        return "time_of_day"
    if _DATE_TIME.fullmatch(value):
        return "date_time"
    return "unrecognized"


async def inspect_paper_account_update(
    settings: Settings,
    *,
    explicit_observer_client_id: str | None,
    explicit_primary_client_id: str | None,
    broker_factory=IB,
    candidates_factory=None,
) -> dict[str, object]:
    observer_id = _validate_settings(settings, explicit_observer_client_id, explicit_primary_client_id)
    if candidates_factory is None:
        def candidates_factory():
            return IBGatewayClient(settings).connection_candidates()
    candidates = [item for item in candidates_factory() if item.get("mode") == "paper"]
    if not candidates:
        raise TradingValidationError("No Paper broker endpoint is configured")

    broker = None
    errors: list[Exception] = []
    for candidate in candidates:
        broker = broker_factory()
        try:
            await asyncio.wait_for(
                broker.connectAsync(
                    candidate["host"], candidate["port"], clientId=observer_id,
                    timeout=settings.ib_connect_timeout_seconds, readonly=True,
                    account=settings.ib_paper_account, fetchFields=StartupFetchNONE,
                ),
                timeout=settings.ib_connect_timeout_seconds,
            )
            break
        except asyncio.CancelledError:
            broker.disconnect()
            raise
        except Exception as exc:
            errors.append(exc)
            broker.disconnect()
            broker = None
    if broker is None:
        raise TradingConnectionError("Could not connect the Paper account observer") from None

    account = settings.ib_paper_account
    accounts = tuple(broker.managedAccounts())
    if (not broker.isConnected() or accounts != (account,) or not account.startswith("DU")):
        broker.disconnect()
        raise TradingValidationError("The observer is not connected to the sole configured Paper account")

    loop = asyncio.get_running_loop()
    finished: asyncio.Future[str] = loop.create_future()
    counts = {"account_value_rows": 0, "portfolio_rows": 0, "timestamp_callbacks": 0}
    invalid = False
    overflow = False
    broker_time_shape = "missing"
    broker_time_received_at: datetime | None = None
    request_error = False
    subscribed = False

    def update_account_value(key, value, currency, callback_account):
        nonlocal invalid, overflow
        if (not all(isinstance(item, str) for item in (key, value, currency, callback_account))
                or callback_account != account or len(key) > 128 or len(value) > 256 or len(currency) > 16):
            invalid = True
            return
        if counts["account_value_rows"] >= MAX_ACCOUNT_VALUE_ROWS:
            overflow = True
        else:
            counts["account_value_rows"] += 1

    def update_portfolio(contract, position, market_price, market_value, average_cost,
                         unrealized_pnl, realized_pnl, callback_account):
        nonlocal invalid, overflow
        numeric = (position, market_price, market_value, average_cost, unrealized_pnl, realized_pnl)
        if (callback_account != account or not isinstance(getattr(contract, "secType", None), str)
                or any(isinstance(value, bool) or not isinstance(value, (int, float))
                       or not math.isfinite(value) for value in numeric)):
            invalid = True
            return
        if counts["portfolio_rows"] >= MAX_PORTFOLIO_ROWS:
            overflow = True
        else:
            counts["portfolio_rows"] += 1

    def update_account_time(value):
        nonlocal invalid, broker_time_shape, broker_time_received_at
        counts["timestamp_callbacks"] += 1
        if not isinstance(value, str) or not value or len(value) > 32:
            invalid = True
            return
        broker_time_shape = _timestamp_shape(value)
        broker_time_received_at = datetime.now(UTC)

    def account_download_end(callback_account):
        nonlocal invalid
        if callback_account != account:
            invalid = True
        if not finished.done():
            finished.set_result(callback_account)

    def on_error(_request_id, _code, _message, _contract):
        nonlocal request_error
        request_error = True

    # This wrapper is dedicated to this one account update request. Do not
    # forward rows into ib_async's shared caches or emit broker values.
    broker.wrapper.updateAccountValue = update_account_value
    broker.wrapper.updatePortfolio = update_portfolio
    broker.wrapper.updateAccountTime = update_account_time
    broker.wrapper.accountDownloadEnd = account_download_end
    broker.errorEvent.connect(on_error)
    try:
        broker.client.reqAccountUpdates(True, account)
        subscribed = True
        await asyncio.wait_for(finished, timeout=settings.ib_request_timeout_seconds)
        if (request_error or invalid or overflow or not broker.isConnected()
                or tuple(broker.managedAccounts()) != accounts):
            raise TradingConnectionError("Paper account update probe failed validation")
        if counts["timestamp_callbacks"] == 0:
            raise TradingConnectionError("Broker did not return an account-update timestamp")
        return {
            "status": "observed",
            "backend": candidate.get("backend", "unknown"),
            "account_value_row_count": counts["account_value_rows"],
            "portfolio_row_count": counts["portfolio_rows"],
            "broker_time_callback_count": counts["timestamp_callbacks"],
            "broker_time_shape": broker_time_shape,
            "broker_time_received_at": broker_time_received_at.isoformat() if broker_time_received_at else None,
            "account_download_complete": True,
            "broker_value_freshness_verified": False,
            "account_completeness_verified": False,
            "authorizes_execution": False,
            "notice": "Callback counts and timestamp shape only; no account values are returned. This does not prove freshness, complete FX valuation or execution readiness.",
        }
    finally:
        try:
            if subscribed and broker.isConnected():
                broker.client.reqAccountUpdates(False, account)
        finally:
            broker.errorEvent.disconnect(on_error)
            broker.disconnect()


def main() -> int:
    logging.disable(logging.CRITICAL)
    try:
        settings = Settings()
        result = asyncio.run(inspect_paper_account_update(
            settings,
            explicit_observer_client_id=os.environ.get("IB_ACCOUNT_OBSERVER_CLIENT_ID"),
            explicit_primary_client_id=os.environ.get("IB_CLIENT_ID"),
        ))
    except Exception as exc:
        print(json.dumps({"status": "unavailable", "error_type": type(exc).__name__,
                          "notice": "Check Paper endpoint and distinct client IDs without sharing account data."}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
