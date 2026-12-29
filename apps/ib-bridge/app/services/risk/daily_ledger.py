"""Conservative daily exposure ledger; not an execution gate until broker reconciliation exists."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from dataclasses import dataclass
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


def _request_id(value: str) -> None:
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or len(value) > 256):
        raise LedgerError("A bounded request ID is required")


def _day(timestamp: datetime, timezone: str) -> str:
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise LedgerError("A timezone-aware broker timestamp is required")
    return timestamp.astimezone(ZoneInfo(timezone)).date().isoformat()


@dataclass(frozen=True)
class ExposureFill:
    execution_id: str
    request_id: str | None
    amount: str
    executed_at: datetime
    evidence_json: str | None = None


def _correction_root(execution_id: str) -> str | None:
    root, separator, suffix = execution_id.rpartition(".")
    return root if separator and root and suffix.isascii() and suffix.isdigit() else None


_MAX_CORRECTION_SCAN_ROWS = 100_000
_MAX_AUDIT_ROWS = 100_000


def _stored_correction_roots(db, account: str) -> tuple[dict[str, str], int]:
    # Never treat a truncated scan as complete: a later row could contain a
    # correction of an execution we are about to compare or record.
    roots: dict[str, str] = {}
    count = 0
    for (execution_id,) in db.execute(
            "SELECT execution_id FROM exposure_fill WHERE account=?", (account,)):
        count += 1
        if count > _MAX_CORRECTION_SCAN_ROWS:
            raise LedgerError("Execution history exceeds the supported correction scan limit")
        root = _correction_root(execution_id)
        if root is not None:
            if root in roots and roots[root] != execution_id:
                raise LedgerError("Execution corrections require reconciliation")
            roots[root] = execution_id
    return roots, count


def _secure_directory(directory: Path) -> None:
    """Reject redirectable or publicly writable ancestors (sticky /tmp is allowed)."""
    uid = os.geteuid()
    for current in (directory, *directory.parents):
        try:
            info = current.lstat()
        except OSError as exc:
            raise LedgerError("Ledger directory is unavailable") from exc
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, uid}:
            raise LedgerError("Ledger directory ownership or type is unsafe")
        if current == directory:
            if (info.st_uid != uid or stat.S_IMODE(info.st_mode) & 0o077
                    or stat.S_IMODE(info.st_mode) & 0o700 != 0o700):
                raise LedgerError("Ledger directory must be private and owned by the process user")
        elif info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            raise LedgerError("Ledger directory ancestor permits unsafe modification")


def _secure_regular(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise LedgerError("Ledger file is unavailable") from exc
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
            or mode & 0o077 or mode & 0o600 != 0o600):
        raise LedgerError("Ledger file ownership, permissions or identity are unsafe")
    return info


def _check_sidecars(path: Path) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        try:
            sidecar.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise LedgerError("Ledger sidecar is unavailable") from exc
        _secure_regular(sidecar)


class DailyExposureLedger:
    """Tracks gross fills plus all reservations in account base-currency micros.

    No claim of completeness is made: external broker activity, reconnects, order
    amendments and startup reconciliation are not yet connected. Never use this
    class alone to authorize live orders.
    """

    def __init__(self, path: str, *, broker_mode: str, read_only: bool = False):
        if not isinstance(broker_mode, str) or broker_mode not in {"paper", "live"}:
            raise LedgerError("An explicit paper or live broker mode is required")
        self._broker_mode = broker_mode
        self._read_only = read_only
        self._initializing = not read_only
        # Require a pre-provisioned private directory. Do not follow symlinks or
        # silently alter permissions on existing files.
        self.path = os.path.abspath(os.fspath(path))
        target = Path(self.path)
        _secure_directory(target.parent)
        _check_sidecars(target)
        if read_only:
            info = _secure_regular(target)
            self._identity = (info.st_dev, info.st_ino)
            self._initializing = False
            with self._read_transaction() as db:
                tables = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'")}
                required = {"exposure_ledger_identity", "exposure_account", "exposure_reservation",
                            "exposure_fill", "exposure_fill_evidence"}
                if not required.issubset(tables):
                    raise LedgerError("Execution ledger schema is unavailable")
            return
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        except OSError as exc:
            raise LedgerError("Ledger file cannot be safely created") from exc
        else:
            os.close(fd)
        info = _secure_regular(target)
        self._identity = (info.st_dev, info.st_ino)
        _check_sidecars(target)
        with self._transaction() as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'")}
            if "exposure_ledger_identity" not in tables:
                if tables:
                    raise LedgerError("Legacy ledger lacks broker mode identity; explicit offline migration is required")
                db.execute("""CREATE TABLE exposure_ledger_identity (
                    slot INTEGER PRIMARY KEY CHECK(slot=1), provider TEXT NOT NULL, broker_mode TEXT NOT NULL,
                    schema_version INTEGER NOT NULL)""")
                db.execute("INSERT INTO exposure_ledger_identity VALUES (1, 'IBKR', ?, 1)", (broker_mode,))
            self._assert_mode_identity(db)
            db.execute("CREATE TABLE IF NOT EXISTS exposure_account (account TEXT PRIMARY KEY, currency TEXT NOT NULL, timezone TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS exposure_reservation (
                account TEXT NOT NULL, request_id TEXT NOT NULL, amount INTEGER NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL, terminal_at TEXT,
                PRIMARY KEY(account, request_id), FOREIGN KEY(account) REFERENCES exposure_account(account))""")
            db.execute("""CREATE TABLE IF NOT EXISTS exposure_pair_evidence (
                account TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                first_amount INTEGER NOT NULL, second_amount INTEGER NOT NULL,
                PRIMARY KEY(account, request_id),
                FOREIGN KEY(account, request_id) REFERENCES exposure_reservation(account, request_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS exposure_fill (
                account TEXT NOT NULL, execution_id TEXT NOT NULL, request_id TEXT,
                trading_day TEXT NOT NULL, amount INTEGER NOT NULL, executed_at TEXT NOT NULL,
                PRIMARY KEY(account, execution_id), FOREIGN KEY(account) REFERENCES exposure_account(account))""")
            db.execute("""CREATE TABLE IF NOT EXISTS exposure_fill_evidence (
                account TEXT NOT NULL, execution_id TEXT NOT NULL, evidence_json TEXT NOT NULL,
                PRIMARY KEY(account, execution_id),
                FOREIGN KEY(account, execution_id) REFERENCES exposure_fill(account, execution_id))""")
        self._initializing = False

    def _assert_mode_identity(self, db) -> None:
        try:
            rows = db.execute("SELECT slot, provider, broker_mode, schema_version FROM exposure_ledger_identity").fetchall()
        except sqlite3.DatabaseError as exc:
            raise LedgerError("Ledger broker mode identity is unavailable or invalid") from exc
        if rows != [(1, "IBKR", self._broker_mode, 1)]:
            raise LedgerError("Ledger broker mode identity does not match")

    def _assert_file_identity(self) -> None:
        path = Path(self.path)
        _secure_directory(path.parent)
        info = _secure_regular(path)
        if (info.st_dev, info.st_ino) != self._identity:
            raise LedgerError("Ledger file identity changed")
        _check_sidecars(path)

    @contextmanager
    def _transaction(self):
        if self._read_only:
            raise LedgerError("This ledger was opened read-only")
        self._assert_file_identity()
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            self._assert_file_identity()
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            if not self._initializing:
                self._assert_mode_identity(db)
            yield db
            self._assert_file_identity()
            self._assert_mode_identity(db)
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def _read_transaction(self):
        """Open one consistent SQLite snapshot without creating or changing files."""
        self._assert_file_identity()
        _check_sidecars(Path(self.path))
        uri = Path(self.path).as_uri() + "?mode=ro"
        try:
            db = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
        except sqlite3.DatabaseError:
            raise LedgerError("Execution ledger cannot be opened for reading") from None
        try:
            self._assert_file_identity()
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN")
            self._assert_mode_identity(db)
            yield db
            self._assert_file_identity()
            self._assert_mode_identity(db)
            db.rollback()
        except sqlite3.DatabaseError:
            try:
                db.rollback()
            except sqlite3.DatabaseError:
                pass
            raise LedgerError("Execution ledger read failed") from None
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
        # SQLite SUM uses signed 64-bit integers and can overflow even when
        # every stored amount is individually valid. Python integers retain
        # the exact conservative total across arbitrarily many rows.
        reserved = sum(row[0] for row in db.execute(
            "SELECT amount FROM exposure_reservation WHERE account=?", (account,)))
        filled = sum(row[0] for row in db.execute(
            "SELECT amount FROM exposure_fill WHERE account=? AND trading_day=?", (account, day)))
        return reserved, filled

    def reserve(self, account: str, request_id: str, amount: str, limit: str, at: datetime) -> None:
        amount_units, limit_units = _units(amount), _units(limit)
        _request_id(request_id)
        with self._transaction() as db:
            _, timezone = self._config(db, account)
            day = _day(at, timezone)
            existing = db.execute("SELECT amount, status FROM exposure_reservation WHERE account=? AND request_id=?", (account, request_id)).fetchone()
            if existing:
                pair_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='exposure_pair_evidence'").fetchone()
                if pair_table and db.execute("SELECT 1 FROM exposure_pair_evidence WHERE account=? AND request_id=?",
                                             (account, request_id)).fetchone():
                    raise LedgerError("Pair reservation cannot be reused as a single reservation")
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

    def reserve_pair(self, account: str, request_id: str, leg_amounts: tuple[str, str],
                     limit: str, at: datetime, *, fingerprint: str) -> None:
        """Reserve both OCA legs atomically. This is not execution authorization."""
        _request_id(request_id)
        if (not isinstance(fingerprint, str) or len(fingerprint) != 64
                or any(c not in "0123456789abcdef" for c in fingerprint)):
            raise LedgerError("A SHA-256 fingerprint is required")
        if not isinstance(leg_amounts, tuple) or len(leg_amounts) != 2:
            raise LedgerError("Exactly two leg amounts are required")
        amounts = tuple(_units(value) for value in leg_amounts)
        total = sum(amounts)
        if total > 2**63 - 1:
            raise LedgerError("Combined reservation exceeds supported range")
        limit_units = _units(limit)
        with self._transaction() as db:
            _, timezone = self._config(db, account)
            day = _day(at, timezone)
            # Separate evidence prevents a legacy single reservation from
            # being silently reused for a different pair with the same total.
            existing = db.execute("SELECT amount, status FROM exposure_reservation WHERE account=? AND request_id=?",
                                  (account, request_id)).fetchone()
            evidence = db.execute("SELECT fingerprint, first_amount, second_amount FROM exposure_pair_evidence "
                                  "WHERE account=? AND request_id=?", (account, request_id)).fetchone()
            if existing:
                if existing != (total, "active") or evidence != (fingerprint, *amounts):
                    raise LedgerError("Pair request identity differs or is terminal")
                return
            if evidence:
                raise LedgerError("Pair evidence exists without a reservation")
            reserved, filled = self._totals(db, account, day)
            if reserved + filled + total > limit_units:
                raise LedgerError("Conservative daily exposure limit exceeded")
            db.execute("INSERT INTO exposure_reservation VALUES (?, ?, ?, 'active', ?, NULL)",
                       (account, request_id, total, at.astimezone(UTC).isoformat()))
            db.execute("INSERT INTO exposure_pair_evidence VALUES (?, ?, ?, ?, ?)",
                       (account, request_id, fingerprint, *amounts))

    def record_fill(self, account: str, execution_id: str, request_id: str | None, amount: str, executed_at: datetime) -> None:
        self.record_fills(account, [ExposureFill(execution_id, request_id, amount, executed_at)])

    def record_fills(self, account: str, fills: list[ExposureFill]) -> None:
        """Atomically ingest valued fills; never infer broker completeness or release reservations."""
        if not isinstance(fills, list) or len(fills) > 2000:
            raise LedgerError("A bounded list of at most 2000 fills is required")
        validated = []
        for fill in fills:
            if not isinstance(fill, ExposureFill):
                raise LedgerError("Invalid fill")
            if (not isinstance(fill.execution_id, str) or not fill.execution_id.strip()
                    or fill.execution_id != fill.execution_id.strip() or len(fill.execution_id) > 256):
                raise LedgerError("A bounded broker execution ID is required")
            if (fill.request_id is not None and
                    (not isinstance(fill.request_id, str) or not fill.request_id.strip()
                     or fill.request_id != fill.request_id.strip() or len(fill.request_id) > 256)):
                raise LedgerError("Invalid request ID")
            if not isinstance(fill.executed_at, datetime):
                raise LedgerError("A timezone-aware broker timestamp is required")
            if fill.evidence_json is not None:
                if not isinstance(fill.evidence_json, str) or len(fill.evidence_json) > 8192:
                    raise LedgerError("Execution evidence is invalid or too large")
                try:
                    evidence = json.loads(fill.evidence_json)
                    canonical = json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False)
                    if not isinstance(evidence, dict) or canonical != fill.evidence_json:
                        raise ValueError("evidence must be a canonical object")
                except (ValueError, TypeError, RecursionError) as exc:
                    raise LedgerError("Execution evidence is invalid") from exc
            validated.append((fill, _units(fill.amount)))
        with self._transaction() as db:
            _, timezone = self._config(db, account)
            # The prototype has no correction resolution. Detect both existing
            # conflicts and new variants before claiming any successful batch.
            roots, stored_count = _stored_correction_roots(db, account)
            for fill, amount_units in validated:
                day = _day(fill.executed_at, timezone)
                stamp = fill.executed_at.astimezone(UTC).isoformat()
                root = _correction_root(fill.execution_id)
                if root is not None and root in roots and roots[root] != fill.execution_id:
                    raise LedgerError("Execution corrections require reconciliation")
                existing = db.execute("SELECT request_id, trading_day, amount, executed_at FROM exposure_fill WHERE account=? AND execution_id=?", (account, fill.execution_id)).fetchone()
                expected = (fill.request_id, day, amount_units, stamp)
                if existing:
                    if existing != expected:
                        raise LedgerError("Execution ID already exists with different details")
                    prior_evidence = db.execute("SELECT evidence_json FROM exposure_fill_evidence WHERE account=? AND execution_id=?", (account, fill.execution_id)).fetchone()
                    if (prior_evidence[0] if prior_evidence else None) != fill.evidence_json:
                        raise LedgerError("Execution evidence differs or is unavailable; reconcile manually")
                else:
                    if stored_count >= _MAX_CORRECTION_SCAN_ROWS:
                        raise LedgerError("Execution history exceeds the supported correction scan limit")
                    stored_count += 1
                    db.execute("INSERT INTO exposure_fill VALUES (?, ?, ?, ?, ?, ?)", (account, fill.execution_id, fill.request_id, day, amount_units, stamp))
                    if fill.evidence_json is not None:
                        db.execute("INSERT INTO exposure_fill_evidence VALUES (?, ?, ?)", (account, fill.execution_id, fill.evidence_json))
                if root is not None:
                    roots[root] = fill.execution_id

    def compare_observed_fills(self, account: str, fills: list[ExposureFill]) -> dict[str, object]:
        """Compare a bounded observation with one account's ledger, without resolving it."""
        if not isinstance(fills, list) or len(fills) > 2000:
            raise LedgerError("A bounded list of at most 2000 fills is required")
        seen: set[str] = set()
        roots: dict[str, str] = {}
        for fill in fills:
            if (not isinstance(fill, ExposureFill) or not isinstance(fill.execution_id, str)
                    or not fill.execution_id.strip() or fill.execution_id != fill.execution_id.strip()
                    or len(fill.execution_id) > 256):
                raise LedgerError("Execution identity is unavailable")
            if fill.execution_id in seen:
                raise LedgerError("Duplicate execution IDs make comparison ambiguous")
            seen.add(fill.execution_id)
            root = _correction_root(fill.execution_id)
            if root is not None and root in roots and roots[root] != fill.execution_id:
                raise LedgerError("Execution corrections require reconciliation")
            if root is not None:
                roots[root] = fill.execution_id
        missing: list[str] = []
        conflicting: list[str] = []
        exact = found = 0
        with self._read_transaction() as db:
            _, timezone = self._config(db, account)
            local_roots, local_count = _stored_correction_roots(db, account)
            for fill in fills:
                root = _correction_root(fill.execution_id)
                if root is not None and root in local_roots and local_roots[root] != fill.execution_id:
                    raise LedgerError("Execution corrections require reconciliation")
                if not isinstance(fill.executed_at, datetime) or not isinstance(fill.evidence_json, str) or len(fill.evidence_json) > 8192:
                    raise LedgerError("Execution timestamp and source evidence are required")
                try:
                    evidence = json.loads(fill.evidence_json)
                    if not isinstance(evidence, dict) or json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False) != fill.evidence_json:
                        raise ValueError("noncanonical evidence")
                except (ValueError, TypeError, RecursionError) as exc:
                    raise LedgerError("Execution evidence is invalid") from exc
                day = _day(fill.executed_at, timezone)
                stamp = fill.executed_at.astimezone(UTC).isoformat()
                amount = _units(fill.amount)
                row = db.execute("""SELECT f.request_id, f.trading_day, f.amount, f.executed_at, e.evidence_json
                    FROM exposure_fill f LEFT JOIN exposure_fill_evidence e
                    ON e.account=f.account AND e.execution_id=f.execution_id
                    WHERE f.account=? AND f.execution_id=?""", (account, fill.execution_id)).fetchone()
                if row is None:
                    missing.append(fill.execution_id)
                else:
                    found += 1
                    if row == (fill.request_id, day, amount, stamp, fill.evidence_json):
                        exact += 1
                    else:
                        conflicting.append(fill.execution_id)
        return {"broker_mode": self._broker_mode, "observed_count": len(fills), "exact_evidence_count": exact,
                "observed_not_recorded_count": len(missing), "conflicting_count": len(conflicting),
                "local_not_observed_count": local_count - found, "local_total_count": local_count,
                "observed_not_recorded_sample": missing[:50], "conflicting_sample": conflicting[:50],
                "samples_truncated": len(missing) > 50 or len(conflicting) > 50,
                "compared_at": datetime.now(UTC).isoformat(), "history_complete": False, "reconciled": False,
                "authorizes_execution": False, "authorizes_live_execution": False,
                "notice": "Broker visibility and history may be incomplete; local records not seen can be outside the broker's window. "
                          "A zero difference is not reconciliation, order status, or permission to trade."}

    def confirm_terminal(self, account: str, request_id: str, status: str, at: datetime) -> None:
        _request_id(request_id)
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

    def audit_reservations(self, account: str) -> dict[str, int | bool]:
        """Inspect recorded attribution without releasing or authorizing anything.

        A linked fill is local evidence only. Missing fills and terminal states
        cannot establish broker completeness.
        """
        with self._read_transaction() as db:
            self._config(db, account)
            reservations = {}
            for request_id, amount, status in db.execute(
                    "SELECT request_id, amount, status FROM exposure_reservation WHERE account=?", (account,)):
                if len(reservations) >= _MAX_AUDIT_ROWS:
                    raise LedgerError("Reservation history exceeds the supported audit limit")
                if type(amount) is not int or amount <= 0 or status not in {"active", "filled", "cancelled", "rejected"}:
                    raise LedgerError("Reservation evidence is invalid")
                reservations[request_id] = (amount, status)
            linked = {}
            unlinked = unknown = 0
            for index, (request_id, amount) in enumerate(db.execute(
                    "SELECT request_id, amount FROM exposure_fill WHERE account=?", (account,))):
                if index >= _MAX_AUDIT_ROWS:
                    raise LedgerError("Fill history exceeds the supported audit limit")
                if type(amount) is not int or amount <= 0:
                    raise LedgerError("Fill evidence is invalid")
                if request_id is None:
                    unlinked += 1
                elif request_id not in reservations:
                    unknown += 1
                else:
                    linked[request_id] = linked.get(request_id, 0) + amount
            return {
                "reservation_count": len(reservations),
                "linked_reservation_count": len(linked),
                "unlinked_fill_count": unlinked,
                "unknown_request_fill_count": unknown,
                "over_reservation_count": sum(amount > reservations[key][0] for key, amount in linked.items()),
                "terminal_without_linked_fill_count": sum(
                    status != "active" and key not in linked for key, (_, status) in reservations.items()),
                "reconciled": False,
                "authorizes_execution": False,
            }

    def snapshot(self, account: str, at: datetime) -> dict[str, object]:
        with self._read_transaction() as db:
            currency, timezone = self._config(db, account)
            day = _day(at, timezone)
            reserved, filled = self._totals(db, account, day)
            return {"account": account, "broker_mode": self._broker_mode, "currency": currency, "trading_day": day,
                    "reserved_micros": reserved, "filled_micros": filled,
                    "reconciled": False, "authorizes_execution": False, "authorizes_live_execution": False}
