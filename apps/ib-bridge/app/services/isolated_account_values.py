"""Bounded account-value snapshots on a short-lived read-only IB connection."""

import asyncio
import math
from datetime import UTC, datetime

from ib_async import AccountValue, IB

from app.core.errors import TradingConnectionError, TradingValidationError
from app.services.bounded_execution_collector import _install_wire_limit

MAX_ROWS = 2048
MAX_ACCOUNT_LENGTH = 1024
MAX_TAG_LENGTH = 128
MAX_VALUE_LENGTH = 512
MAX_CURRENCY_LENGTH = 16
_INFORMATIONAL_ERROR_CODES = frozenset({2104, 2106, 2107, 2108, 2158})


class IsolatedAccountValues:
    def __init__(self, account: str):
        self.account = account
        self.rows: list[AccountValue] = []
        self.future: asyncio.Future[tuple[list[AccountValue], datetime]] = asyncio.get_running_loop().create_future()

    def _fail(self, message: str) -> None:
        if not self.future.done():
            self.future.set_exception(TradingConnectionError(message))

    def on_value(self, tag: str, value: str, currency: str, account: str) -> None:
        if self.future.done():
            return
        if (not isinstance(tag, str) or not tag or len(tag) > MAX_TAG_LENGTH
                or not isinstance(value, str) or len(value) > MAX_VALUE_LENGTH
                or not isinstance(currency, str) or len(currency) > MAX_CURRENCY_LENGTH
                or not isinstance(account, str) or len(account) > MAX_ACCOUNT_LENGTH
                or account != self.account):
            self._fail("Broker account value snapshot contains invalid data")
            return
        if len(self.rows) >= MAX_ROWS:
            self._fail("Broker account value snapshot exceeded the observation limit")
            return
        self.rows.append(AccountValue(account, tag, value, currency, ""))

    def on_end(self, account: str) -> None:
        if self.future.done():
            return
        if account != self.account or not self.rows:
            self._fail("Broker account value snapshot is incomplete")
            return
        self.future.set_result((list(self.rows), datetime.now(UTC)))

    def on_error(self, _request_id: int, code: int, _message: str, _contract: object) -> None:
        if type(code) is int and code >= 200 and code not in _INFORMATIONAL_ERROR_CODES:
            self._fail("Broker rejected the account value snapshot")


async def observe_isolated_account_values(
    *, host: str, port: int, client_id: int, account: str, timeout: float, broker_factory=IB,
) -> tuple[list[AccountValue], datetime]:
    """Request one account's streaming-value snapshot and disconnect immediately."""
    if (not isinstance(host, str) or not host or type(port) is not int or not 1 <= port <= 65535
            or type(client_id) is not int or not 0 < client_id < 2_147_483_647
            or not isinstance(account, str) or not account.strip() or len(account) > MAX_ACCOUNT_LENGTH
            or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 300):
        raise TradingValidationError("Invalid isolated account value observation parameters")

    broker = broker_factory()
    collector = None

    def connection_closed():
        if collector is not None and not collector.future.done():
            collector._fail("Isolated broker connection closed")
        broker.wrapper.reset()

    def wire_violation():
        if collector is not None:
            collector._fail("Isolated account value message exceeds safe bounds")

    try:
        broker.wrapper.connectionClosed = connection_closed
        _install_wire_limit(broker.client, wire_violation)
        await asyncio.wait_for(
            broker.client.connectAsync(host, port, client_id, timeout), timeout=timeout,
        )
        accounts = tuple(broker.client.getAccounts())
        if (not broker.client.isReady() or not accounts
                or any(not isinstance(item, str) or not item.strip() for item in accounts)
                or len(set(accounts)) != len(accounts) or account not in accounts
                or tuple(broker.managedAccounts()) != accounts):
            raise TradingConnectionError("Observation account is unavailable on the isolated connection")

        collector = IsolatedAccountValues(account)
        broker.wrapper.updateAccountValue = collector.on_value
        broker.wrapper.accountDownloadEnd = collector.on_end
        broker.errorEvent.connect(collector.on_error)
        broker.client.reqAccountUpdates(True, account)
        rows, observed_at = await asyncio.wait_for(collector.future, timeout=timeout)
        if (not broker.client.isReady() or tuple(broker.client.getAccounts()) != accounts
                or tuple(broker.managedAccounts()) != accounts):
            raise TradingConnectionError("Isolated broker session changed during account value observation")
        return rows, observed_at
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        raise TradingConnectionError("Broker account value snapshot timed out") from None
    except (TradingConnectionError, TradingValidationError):
        raise
    except Exception:
        raise TradingConnectionError("Isolated broker account value observation failed") from None
    finally:
        try:
            if collector is not None:
                broker.errorEvent.disconnect(collector.on_error)
                if not collector.future.done():
                    collector.future.cancel()
        finally:
            broker.client.disconnect()
