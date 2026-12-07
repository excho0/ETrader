"""Conservative daily exposure ledger; not an execution gate until broker reconciliation exists."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from zoneinfo import ZoneInfo


class LedgerError(ValueError):
    pass


def _units(value: str) -> int:
    try:
        if not isinstance(value, str) or len(value) > 128:
            raise LedgerError("Amount must be a bounded decimal string")
        number = Decimal(value)
        if not number.is_finite() or abs(number.adjusted()) > 100:
            raise LedgerError("Amount is outside the supported range")
        # Decimal's process-wide context can round very long fractions; use
        # enough precision to ensure the six-place check is exact.
        with localcontext() as context:
            context.prec = max(28, len(number.as_tuple().digits) + 10)
            scaled = number * 1_000_000
        if not number.is_finite() or number <= 0 or scaled != scaled.to_integral_value():
            raise LedgerError("Amount must be positive and have at most six decimal places")
        result = int(scaled)
        if result > 2**63 - 1:
            raise LedgerError("Amount exceeds supported range")
        return result
    except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
        raise LedgerError("Invalid amount") from exc


def _day(timestamp: datetime, timezone: str) -> str:
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise LedgerError("A timezone-aware broker timestamp is required")
    return timestamp.astimezone(ZoneInfo(timezone)).date().isoformat()


class DailyExposureLedger:
    """Tracks gross fills plus all reservations in account base-currency micros.

    No claim of completeness is made: external broker activity, reconnects, order
    amendments and startup reconciliation are not yet connected. Never use this
    class alone to authorize live orders.
    """

    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS exposure_account (account TEXT PRIMARY KEY, currency TEXT NOT NULL, timezone TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS exposure_reservation (
                account TEXT NOT NULL, request_id TEXT NOT NULL, amount INTEGER NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, terminal_at TEXT,
                PRIMARY KEY(account, request_id), FOREIGN KEY(account) REFERENCES exposure_account(account))""")
            db.execute("""CREATE TABLE IF NOT EXISTS exposure_fill (
                account TEXT NOT NULL, execution_id TEXT NOT NULL, request_id TEXT,
                trading_day TEXT NOT NULL, amount INTEGER NOT NULL, executed_at TEXT NOT NULL,
                PRIMARY KEY(account, execution_id), FOREIGN KEY(account) REFERENCES exposure_account(account))""")

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def configure(self, account: str, currency: str, timezone: str) -> None:
        if not account or not currency or currency != currency.upper() or not timezone:
            raise LedgerError("Account, uppercase currency and timezone are required")
        ZoneInfo(timezone)
        with self._transaction() as db:
            prior = db.execute("SELECT currency, timezone FROM exposure_account WHERE account=?", (account,)).fetchone()
            if prior and prior != (currency, timezone):
                raise LedgerError("Existing account currency or trading timezone cannot be changed")
            db.execute("INSERT OR IGNORE INTO exposure_account VALUES (?, ?, ?)", (account, currency, timezone))

    @staticmethod
    def _config(db, account):
        row = db.execute("SELECT currency, timezone FROM exposure_account WHERE account=?", (account,)).fetchone()
        if row is None:
            raise LedgerError("Account is not configured")
        return row

    @staticmethod
    def _totals(db, account, day):
        # Even a terminal order can have fills not yet received. Until broker
        # execution reconciliation exists, never release any reservation.
        reserved = db.execute("SELECT COALESCE(SUM(amount),0) FROM exposure_reservation WHERE account=?", (account,)).fetchone()[0]
        filled = db.execute("SELECT COALESCE(SUM(amount),0) FROM exposure_fill WHERE account=? AND trading_day=?", (account, day)).fetchone()[0]
        return reserved, filled

    def reserve(self, account: str, request_id: str, amount: str, limit: str, at: datetime) -> None:
        amount_units, limit_units = _units(amount), _units(limit)
        if not request_id:
            raise LedgerError("Request ID is required")
        with self._transaction() as db:
            _, timezone = self._config(db, account)
            day = _day(at, timezone)
            existing = db.execute("SELECT amount, status FROM exposure_reservation WHERE account=? AND request_id=?", (account, request_id)).fetchone()
            if existing:
                if existing[0] != amount_units:
                    raise LedgerError("Request ID already exists with a different amount")
                if existing[1] != "active":
                    raise LedgerError("Terminal reservation cannot be reused")
                return
            reserved, filled = self._totals(db, account, day)
            if reserved + filled + amount_units > limit_units:
                raise LedgerError("Conservative daily exposure limit exceeded")
            db.execute("INSERT INTO exposure_reservation VALUES (?, ?, ?, 'active', ?, NULL)",
                       (account, request_id, amount_units, at.astimezone(UTC).isoformat()))

    def record_fill(self, account: str, execution_id: str, request_id: str | None, amount: str, executed_at: datetime) -> None:
        amount_units = _units(amount)
        if not execution_id:
            raise LedgerError("Broker execution ID is required")
        with self._transaction() as db:
            _, timezone = self._config(db, account)
            day = _day(executed_at, timezone)
            stamp = executed_at.astimezone(UTC).isoformat()
            existing = db.execute("SELECT request_id, trading_day, amount, executed_at FROM exposure_fill WHERE account=? AND execution_id=?", (account, execution_id)).fetchone()
            expected = (request_id, day, amount_units, stamp)
            if existing:
                if existing != expected:
                    raise LedgerError("Execution ID already exists with different details")
                return
            db.execute("INSERT INTO exposure_fill VALUES (?, ?, ?, ?, ?, ?)", (account, execution_id, request_id, day, amount_units, stamp))

    def confirm_terminal(self, account: str, request_id: str, status: str, at: datetime) -> None:
        if status not in {"filled", "cancelled", "rejected"}:
            raise LedgerError("A broker-confirmed terminal status is required")
        if at.tzinfo is None or at.utcoffset() is None:
            raise LedgerError("A timezone-aware broker timestamp is required")
        with self._transaction() as db:
            self._config(db, account)
            prior = db.execute("SELECT status FROM exposure_reservation WHERE account=? AND request_id=?", (account, request_id)).fetchone()
            if not prior:
                raise LedgerError("Unknown reservation")
            if prior[0] != "active" and prior[0] != status:
                raise LedgerError("Conflicting terminal status")
            if prior[0] == "active":
                db.execute("UPDATE exposure_reservation SET status=?, terminal_at=? WHERE account=? AND request_id=?", (status, at.astimezone(UTC).isoformat(), account, request_id))

    def snapshot(self, account: str, at: datetime) -> dict[str, object]:
        with self._transaction() as db:
            currency, timezone = self._config(db, account)
            day = _day(at, timezone)
            reserved, filled = self._totals(db, account, day)
            return {"account": account, "currency": currency, "trading_day": day,
                    "reserved_micros": reserved, "filled_micros": filled,
                    "reconciled": False, "authorizes_live_execution": False}
