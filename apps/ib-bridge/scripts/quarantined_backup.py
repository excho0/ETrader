"""Create a consistent SQLite backup that cannot silently authorize execution.

The destination is published only after integrity checks and quarantine. This is
not an automated restore or broker reconciliation procedure.
"""
from __future__ import annotations

import argparse
import math
import os
import sqlite3
import stat
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


class BackupError(Exception):
    pass


_SUPPORTED_MIGRATIONS = {
    '001_initial', '002_audit_event_columns', '003_order_lifecycle', '004_position_snapshots',
    '005_audit_execution_context', '006_approval_mandates', '007_drop_legacy_approval_record',
    '008_submission_intent', '009_submission_correlation', '010_execution_guard', '011_guard_recovery',
    '012_oca_leg_journal',
}


def _prepare_guard_schema(db: sqlite3.Connection) -> None:
    """Install only quarantine columns on the copy, leaving migrations for startup."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {'schema_migration_record', 'audit_event_record', 'idempotency_record', 'order_lifecycle_record'}
    if not required <= tables:
        raise BackupError('Source is not a recognized bridge database')
    migrations = {row[0] for row in db.execute('SELECT migration_id FROM schema_migration_record')}
    if migrations - _SUPPORTED_MIGRATIONS:
        raise BackupError('Source has unsupported migrations; use a matching backup tool')
    columns = {row[1] for row in db.execute('PRAGMA table_info(execution_guard)')}
    base = {'slot', 'token', 'operation', 'created_at'}
    extra = {'phase', 'lock_device', 'lock_inode'}
    if not columns:
        if migrations & {'010_execution_guard', '011_guard_recovery'}:
            raise BackupError('Source guard schema conflicts with its migration records')
        db.execute('''CREATE TABLE execution_guard (
            slot INTEGER PRIMARY KEY CHECK (slot = 1), token TEXT NOT NULL,
            operation TEXT NOT NULL, created_at TEXT NOT NULL,
            phase TEXT NOT NULL, lock_device TEXT, lock_inode TEXT)''')
    else:
        if not base <= columns or ('011_guard_recovery' in migrations and not extra <= columns):
            raise BackupError('Source guard schema is incompatible')
        if 'phase' not in columns:
            db.execute("ALTER TABLE execution_guard ADD COLUMN phase TEXT NOT NULL DEFAULT 'unknown'")
        if 'lock_device' not in columns:
            db.execute('ALTER TABLE execution_guard ADD COLUMN lock_device TEXT')
        if 'lock_inode' not in columns:
            db.execute('ALTER TABLE execution_guard ADD COLUMN lock_inode TEXT')
    guard_columns = list(db.execute('PRAGMA table_info(execution_guard)'))
    if not any(row[1] == 'slot' and row[5] == 1 for row in guard_columns):
        raise BackupError('Source guard does not enforce a unique singleton slot')
    rows = db.execute('SELECT slot, token FROM execution_guard').fetchall()
    if len(rows) > 1 or any(slot != 1 or not token for slot, token in rows):
        raise BackupError('Source guard contents are invalid')


def create_backup(source: str, destination: str, *, timeout_seconds: float = 30) -> None:
    if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
            or not 0 < timeout_seconds <= 300):
        raise BackupError('Backup timeout must be finite and between 0 and 300 seconds')
    source_path = Path(source).absolute()
    destination_path = Path(destination).absolute()
    try:
        info = source_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BackupError('Source must be a regular, singly linked database file')
        if os.path.lexists(destination_path):
            raise BackupError('Destination already exists')
        parent = destination_path.parent.resolve(strict=True)
        target = parent / destination_path.name
        fd, temp_name = tempfile.mkstemp(prefix='.etrader-backup-', suffix='.sqlite', dir=parent)
    except OSError as exc:
        raise BackupError('Cannot access source or destination') from exc

    os.close(fd)
    source_db = None
    backup_db = None
    try:
        source_db = sqlite3.connect(source_path.as_uri() + '?mode=ro', uri=True, timeout=5)
        backup_db = sqlite3.connect(temp_name, timeout=5)
        deadline = time.monotonic() + timeout_seconds

        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise BackupError('SQLite backup timed out')

        source_db.backup(backup_db, pages=256, progress=progress, sleep=0.05)
        after = source_path.lstat()
        if (after.st_dev, after.st_ino, after.st_nlink) != (info.st_dev, info.st_ino, 1):
            raise BackupError('Source database identity changed during backup')
        if backup_db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise BackupError('Backup failed integrity check')
        backup_db.execute('PRAGMA journal_mode=DELETE')
        backup_db.execute('BEGIN IMMEDIATE')
        try:
            _prepare_guard_schema(backup_db)
            now = datetime.now(UTC).isoformat()
            backup_db.execute('''CREATE TABLE IF NOT EXISTS etrader_backup_info (
                backup_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, quarantine TEXT NOT NULL)''')
            backup_db.execute('INSERT INTO etrader_backup_info VALUES (?, ?, ?)',
                              (uuid4().hex, now, 'broker_reconciliation_required'))
            guard = backup_db.execute('SELECT token FROM execution_guard WHERE slot=1').fetchone()
            if guard is None:
                backup_db.execute('''INSERT INTO execution_guard
                    (slot, token, operation, created_at, phase, lock_device, lock_inode)
                    VALUES (1, ?, 'restored_backup_quarantine', ?, 'unknown', NULL, NULL)''',
                    (uuid4().hex, now))
            else:
                backup_db.execute("UPDATE execution_guard SET phase='unknown', lock_device=NULL, lock_inode=NULL WHERE slot=1")
            backup_db.commit()
        except BaseException:
            backup_db.rollback()
            raise
        if backup_db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise BackupError('Quarantined backup failed integrity check')
        backup_db.close()
        backup_db = None
        with open(temp_name, 'rb') as file:
            os.fsync(file.fileno())
        # Hard-link publication is atomic and refuses an existing destination.
        os.link(temp_name, target, follow_symlinks=False)
        os.unlink(temp_name)
        temp_name = ''
        directory_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except (OSError, sqlite3.Error) as exc:
        raise BackupError('Backup could not be completed safely') from exc
    finally:
        if backup_db is not None:
            backup_db.close()
        if source_db is not None:
            source_db.close()
        if temp_name:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', help='Existing bridge SQLite database')
    parser.add_argument('destination', help='New backup file; must not already exist')
    args = parser.parse_args()
    try:
        create_backup(args.source, args.destination)
    except BackupError as exc:
        parser.exit(1, f'Backup failed: {exc}\n')
    print('Backup created in quarantine. Broker reconciliation is required before execution.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
