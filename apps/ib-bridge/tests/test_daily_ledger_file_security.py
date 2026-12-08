import os
import sqlite3
import stat
from datetime import UTC, datetime

import pytest

from app.services.risk.daily_ledger import DailyExposureLedger, LedgerError


def test_new_database_is_private_even_with_permissive_umask(tmp_path):
    old = os.umask(0)
    try:
        ledger = DailyExposureLedger(str(tmp_path / 'ledger.sqlite'), broker_mode='paper')
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(ledger.path).st_mode) == 0o600
    ledger.configure('DU1', 'USD', 'UTC')
    assert ledger.snapshot('DU1', datetime.now(UTC))['reconciled'] is False


def test_existing_permissive_database_is_rejected_without_chmod(tmp_path):
    path = tmp_path / 'ledger.sqlite'
    path.touch(mode=0o600)
    path.chmod(0o644)
    with pytest.raises(LedgerError, match='permissions'):
        DailyExposureLedger(str(path), broker_mode='paper')
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


@pytest.mark.parametrize('kind', ['symlink', 'hardlink'])
def test_linked_database_is_rejected_without_touching_target(tmp_path, kind):
    original, alias = tmp_path / 'original', tmp_path / 'ledger.sqlite'
    original.write_text('preserve')
    original.chmod(0o600)
    if kind == 'symlink':
        alias.symlink_to(original)
    else:
        os.link(original, alias)
    with pytest.raises(LedgerError):
        DailyExposureLedger(str(alias), broker_mode='paper')
    assert original.read_text() == 'preserve'


def test_directory_and_ancestor_must_not_be_publicly_writable(tmp_path):
    public = tmp_path / 'public'
    public.mkdir(mode=0o700)
    private = public / 'private'
    private.mkdir(mode=0o700)
    public.chmod(0o777)
    with pytest.raises(LedgerError, match='ancestor'):
        DailyExposureLedger(str(private / 'ledger.sqlite'), broker_mode='paper')
    public.chmod(0o700)
    private.chmod(0o755)
    with pytest.raises(LedgerError, match='private'):
        DailyExposureLedger(str(private / 'ledger.sqlite'), broker_mode='paper')
    assert not (private / 'ledger.sqlite').exists()


def test_missing_directory_is_not_created(tmp_path):
    missing = tmp_path / 'missing'
    with pytest.raises(LedgerError, match='unavailable'):
        DailyExposureLedger(str(missing / 'ledger.sqlite'), broker_mode='paper')
    assert not missing.exists()


def test_symlink_sidecar_is_rejected(tmp_path):
    target = tmp_path / 'target'
    target.write_text('preserve')
    target.chmod(0o600)
    (tmp_path / 'ledger.sqlite-journal').symlink_to(target)
    with pytest.raises(LedgerError, match='unsafe'):
        DailyExposureLedger(str(tmp_path / 'ledger.sqlite'), broker_mode='paper')
    assert target.read_text() == 'preserve'


def test_replaced_database_is_not_used_by_existing_ledger(tmp_path):
    path = tmp_path / 'ledger.sqlite'
    ledger = DailyExposureLedger(str(path), broker_mode='paper')
    ledger.configure('DU1', 'USD', 'UTC')
    path.rename(tmp_path / 'original.sqlite')
    with sqlite3.connect(path):
        pass
    path.chmod(0o600)
    with pytest.raises(LedgerError, match='identity changed'):
        ledger.snapshot('DU1', datetime.now(UTC))


def test_symlinked_directory_is_rejected(tmp_path):
    real = tmp_path / 'real'
    real.mkdir(mode=0o700)
    alias = tmp_path / 'alias'
    alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(LedgerError, match='type is unsafe'):
        DailyExposureLedger(str(alias / 'ledger.sqlite'), broker_mode='paper')
    assert not (real / 'ledger.sqlite').exists()


def test_existing_sidecar_with_public_permissions_is_rejected(tmp_path):
    sidecar = tmp_path / 'ledger.sqlite-wal'
    sidecar.write_text('untouched')
    sidecar.chmod(0o644)
    with pytest.raises(LedgerError, match='permissions'):
        DailyExposureLedger(str(tmp_path / 'ledger.sqlite'), broker_mode='paper')
    assert sidecar.read_text() == 'untouched'
    assert not (tmp_path / 'ledger.sqlite').exists()
