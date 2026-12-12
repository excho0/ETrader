import os
import sqlite3
from pathlib import Path

import pytest

from app.core.errors import TradingValidationError
from app.db import database, initialize_database
from app.models.trading import OrderPreviewRequest
from app.services import execution_guard, submission_journal
from scripts.quarantined_backup import BackupError, create_backup


@pytest.fixture
def source(tmp_path):
    path = str(tmp_path / 'source.sqlite')
    initialize_database(path)
    yield path
    if not database.is_closed():
        database.close()


def test_backup_contains_committed_intent_but_cannot_execute(source, tmp_path):
    request = OrderPreviewRequest(symbol='ABC', action='BUY', quantity=1, order_type='LMT',
                                  limit_price=1, client_request_id='pending')
    submission_journal.begin('order', request, account='DU1')
    destination = tmp_path / 'backup.sqlite'
    create_backup(source, str(destination))
    assert destination.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(destination) as db:
        assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)
        assert db.execute('SELECT COUNT(*) FROM submission_intent').fetchone() == (1,)
        assert db.execute('SELECT phase, lock_device, lock_inode FROM execution_guard').fetchone() == ('unknown', None, None)
        assert db.execute('SELECT quarantine FROM etrader_backup_info').fetchone() == ('broker_reconciliation_required',)
    database.close()
    initialize_database(str(destination))
    with pytest.raises(TradingValidationError, match='unresolved guard'):
        with execution_guard.hold('must-not-execute'):
            pass
    with pytest.raises(TradingValidationError, match='cannot be proven safe'):
        execution_guard.recover_pre_effect(execution_guard.status()['guard_id'], 'operator')
    assert len(submission_journal.unresolved().intents) == 1


def test_backup_includes_committed_rows_still_in_wal(source, tmp_path):
    database.close()
    destination = tmp_path / 'wal-backup.sqlite'
    with sqlite3.connect(source) as db:
        assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        db.execute('PRAGMA wal_autocheckpoint=0')
        db.execute('CREATE TABLE wal_probe (value TEXT NOT NULL)')
        db.execute('INSERT INTO wal_probe VALUES (?)', ('committed-but-not-checkpointed',))
        db.commit()
        wal_path = Path(source + '-wal')
        assert wal_path.exists() and wal_path.stat().st_size > 32

        create_backup(source, str(destination))

        with sqlite3.connect(destination) as backup:
            assert backup.execute('SELECT value FROM wal_probe').fetchone() == ('committed-but-not-checkpointed',)
            assert backup.execute('PRAGMA integrity_check').fetchone() == ('ok',)


def test_backup_quarantines_a_live_guard_without_changing_source(source, tmp_path):
    destination = tmp_path / 'active.sqlite'
    with execution_guard.hold('active'):
        before = database.execute_sql('SELECT token, phase FROM execution_guard').fetchone()
        create_backup(source, str(destination))
        assert database.execute_sql('SELECT token, phase FROM execution_guard').fetchone() == before
        with sqlite3.connect(destination) as db:
            token, phase, device, inode = db.execute('SELECT token, phase, lock_device, lock_inode FROM execution_guard').fetchone()
        assert token == before[0] and phase == 'unknown' and device is None and inode is None
        execution_guard.assert_owned()


def test_backup_never_overwrites_existing_destination_and_rejects_legacy(source, tmp_path):
    destination = tmp_path / 'existing.sqlite'
    destination.write_bytes(b'do not overwrite')
    with pytest.raises(BackupError, match='already exists'):
        create_backup(source, str(destination))
    assert destination.read_bytes() == b'do not overwrite'
    legacy = tmp_path / 'legacy.sqlite'
    with sqlite3.connect(legacy) as db:
        db.execute('CREATE TABLE execution_guard (slot INTEGER PRIMARY KEY, token TEXT)')
    new = tmp_path / 'invalid.sqlite'
    with pytest.raises(BackupError, match='recognized bridge'):
        create_backup(str(legacy), str(new))
    assert not new.exists()
    assert not list(tmp_path.glob('.etrader-backup-*'))


def test_backup_rejects_symlink_source(source, tmp_path):
    link = tmp_path / 'link.sqlite'
    os.symlink(source, link)
    with pytest.raises(BackupError, match='regular'):
        create_backup(str(link), str(tmp_path / 'copy.sqlite'))
    assert Path(source).exists()


@pytest.mark.parametrize('timeout', [0, -1, float('nan'), float('inf'), 301, True, '30'])
def test_backup_rejects_invalid_timeout_before_creating_artifacts(source, tmp_path, timeout):
    destination = tmp_path / 'invalid-timeout.sqlite'
    with pytest.raises(BackupError, match='finite'):
        create_backup(source, str(destination), timeout_seconds=timeout)
    assert not destination.exists()
    assert not list(tmp_path.glob('.etrader-backup-*'))


def test_legacy_source_copy_is_quarantined_without_migrating_source(source, tmp_path):
    database.close()
    with sqlite3.connect(source) as db:
        db.execute('DROP TABLE execution_guard')
        db.execute('DROP TABLE submission_intent')
        db.execute("DELETE FROM schema_migration_record WHERE migration_id >= '008'")
    destination = tmp_path / 'legacy-copy.sqlite'
    create_backup(source, str(destination))
    with sqlite3.connect(source) as db:
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE name='execution_guard'").fetchone() == (0,)
        assert db.execute('SELECT max(migration_id) FROM schema_migration_record').fetchone()[0].startswith('007')
    with sqlite3.connect(destination) as db:
        assert db.execute('SELECT phase FROM execution_guard').fetchone() == ('unknown',)
        assert db.execute('SELECT max(migration_id) FROM schema_migration_record').fetchone()[0].startswith('007')
    initialize_database(str(destination))
    assert database.execute_sql("SELECT count(*) FROM schema_migration_record WHERE migration_id='011_guard_recovery'").fetchone() == (1,)
    with pytest.raises(TradingValidationError, match='unresolved guard'):
        with execution_guard.hold('must-not-execute'):
            pass


def test_future_or_inconsistent_schema_is_not_published(source, tmp_path):
    database.execute_sql("INSERT INTO schema_migration_record (migration_id, applied_at) VALUES ('999_future', '2026-01-01')")
    destination = tmp_path / 'future.sqlite'
    with pytest.raises(BackupError, match='unsupported migrations'):
        create_backup(source, str(destination))
    assert not destination.exists()


def test_legacy_guard_token_is_retained_and_quarantined(source, tmp_path):
    database.close()
    with sqlite3.connect(source) as db:
        db.execute('DROP TABLE execution_guard')
        db.execute('CREATE TABLE execution_guard (slot INTEGER PRIMARY KEY, token TEXT NOT NULL, operation TEXT NOT NULL, created_at TEXT NOT NULL)')
        db.execute("INSERT INTO execution_guard VALUES (1, 'legacy-token', 'pending', '2026-01-01')")
        db.execute("DELETE FROM schema_migration_record WHERE migration_id = '011_guard_recovery'")
    destination = tmp_path / 'legacy-guard.sqlite'
    create_backup(source, str(destination))
    with sqlite3.connect(destination) as db:
        assert db.execute('SELECT token, phase, lock_device, lock_inode FROM execution_guard').fetchone() == ('legacy-token', 'unknown', None, None)
    with sqlite3.connect(source) as db:
        assert 'phase' not in {row[1] for row in db.execute('PRAGMA table_info(execution_guard)')}
