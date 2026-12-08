import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from app.services.risk.daily_ledger import DailyExposureLedger, LedgerError


@pytest.mark.parametrize('bad', [None, 'auto', 'PAPER', '', True, []])
def test_mode_is_explicit_before_any_file_creation(tmp_path, bad):
    path = tmp_path / 'ledger.sqlite'
    with pytest.raises(LedgerError, match='explicit'):
        DailyExposureLedger(str(path), broker_mode=bad)
    assert not path.exists()


def test_mode_persists_and_other_mode_is_rejected(tmp_path):
    path = str(tmp_path / 'ledger.sqlite')
    paper = DailyExposureLedger(path, broker_mode='paper')
    paper.configure('DU1', 'USD', 'UTC')
    paper.record_fill('DU1', 'x.01', None, '10', datetime(2026, 12, 8, tzinfo=UTC))
    assert DailyExposureLedger(path, broker_mode='paper').snapshot('DU1', datetime(2026, 12, 8, tzinfo=UTC))['broker_mode'] == 'paper'
    with pytest.raises(LedgerError, match='mode identity does not match'):
        DailyExposureLedger(path, broker_mode='live')
    assert paper.snapshot('DU1', datetime(2026, 12, 8, tzinfo=UTC))['filled_micros'] == 10_000_000


def test_legacy_populated_database_is_never_silently_labeled(tmp_path):
    path = tmp_path / 'legacy.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE exposure_account (account TEXT PRIMARY KEY, currency TEXT NOT NULL, timezone TEXT NOT NULL)')
        db.execute('INSERT INTO exposure_account VALUES (?, ?, ?)', ('DU1', 'USD', 'UTC'))
    path.chmod(0o600)
    with pytest.raises(LedgerError, match='offline migration'):
        DailyExposureLedger(str(path), broker_mode='paper')
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT COUNT(*) FROM exposure_account').fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='exposure_ledger_identity'").fetchone()[0] == 0


def test_mode_tampering_is_detected_on_next_transaction(tmp_path):
    path = str(tmp_path / 'ledger.sqlite')
    ledger = DailyExposureLedger(path, broker_mode='paper')
    ledger.configure('DU1', 'USD', 'UTC')
    with sqlite3.connect(path) as db:
        db.execute("UPDATE exposure_ledger_identity SET broker_mode='live'")
    with pytest.raises(LedgerError, match='mode identity does not match'):
        ledger.snapshot('DU1', datetime.now(UTC))


def test_concurrent_first_open_cannot_bind_both_modes(tmp_path):
    path = str(tmp_path / 'ledger.sqlite')
    def attempt(mode):
        try:
            DailyExposureLedger(path, broker_mode=mode)
            return mode
        except LedgerError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ['paper', 'live']))
    assert len([item for item in results if item is not None]) == 1
    assert os.path.exists(path)


def test_unrelated_legacy_schema_cannot_be_silently_labeled(tmp_path):
    path = tmp_path / 'other.sqlite'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE sqlitex_records (value TEXT)')
        db.execute("INSERT INTO sqlitex_records VALUES ('preserve')")
    path.chmod(0o600)
    with pytest.raises(LedgerError, match='offline migration'):
        DailyExposureLedger(str(path), broker_mode='paper')
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT value FROM sqlitex_records').fetchone() == ('preserve',)
