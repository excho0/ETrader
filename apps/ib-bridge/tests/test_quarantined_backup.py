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
    with pytest.raises(BackupError, match='migration 011'):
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
