import os
import shutil
import subprocess

import pytest

from app.db import database, initialize_database
from scripts.encrypt_backup import EncryptionError, encrypt_backup
from scripts.quarantined_backup import create_backup


@pytest.fixture
def backup(tmp_path):
    source = tmp_path / 'source.sqlite'
    initialize_database(str(source))
    path = tmp_path / 'backup.sqlite'
    create_backup(str(source), str(path))
    if not database.is_closed():
        database.close()
    return path


@pytest.mark.skipif(shutil.which('gpg') is None, reason='GnuPG is unavailable')
def test_encrypt_and_decrypt_quarantined_backup(backup, tmp_path):
    home = tmp_path / 'gnupg'
    home.mkdir(mode=0o700)
    env = dict(os.environ, GNUPGHOME=str(home))
    subprocess.run(['gpg', '--batch', '--pinentry-mode', 'loopback', '--passphrase', '',
                    '--quick-generate-key', 'ETrader test <test@example.invalid>', 'rsa2048', 'encr', '0'],
                   check=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    listing = subprocess.check_output(['gpg', '--batch', '--with-colons', '--list-keys'], env=env, text=True,
                                      stderr=subprocess.DEVNULL)
    fingerprint = next(line.split(':')[9] for line in listing.splitlines() if line.startswith('fpr:'))
    encrypted = tmp_path / 'backup.sqlite.gpg'
    encrypt_backup(str(backup), str(encrypted), fingerprint, gpg_home=str(home))
    assert encrypted.stat().st_mode & 0o777 == 0o600
    assert not encrypted.read_bytes().startswith(b'SQLite format 3')
    restored = subprocess.check_output(['gpg', '--batch', '--pinentry-mode', 'loopback', '--passphrase', '',
                                        '--decrypt', str(encrypted)], env=env, stderr=subprocess.DEVNULL)
    assert restored == backup.read_bytes()
    with pytest.raises(EncryptionError, match='already exists'):
        encrypt_backup(str(backup), str(encrypted), fingerprint, gpg_home=str(home))
    with pytest.raises(EncryptionError, match='encryption failed'):
        encrypt_backup(str(backup), str(tmp_path / 'wrong-key.gpg'), 'F' * 40, gpg_home=str(home))
    assert not (tmp_path / 'wrong-key.gpg').exists()
    assert not list(tmp_path.glob('.etrader-encrypted-*'))


def test_rejects_untrusted_inputs_and_bad_fingerprint(backup, tmp_path):
    with pytest.raises(EncryptionError, match='full OpenPGP fingerprint'):
        encrypt_backup(str(backup), str(tmp_path / 'out.gpg'), 'test@example.invalid')
    unquarantined = tmp_path / 'unquarantined.sqlite'
    initialize_database(str(unquarantined))
    database.close()
    with pytest.raises(EncryptionError, match='quarantined|safely|standalone'):
        encrypt_backup(str(unquarantined), str(tmp_path / 'out.gpg'), 'A' * 40)
    assert not (tmp_path / 'out.gpg').exists()

    sidecar = backup.with_name(backup.name + '-wal')
    sidecar.write_bytes(b'pending WAL')
    with pytest.raises(EncryptionError, match='sidecars'):
        encrypt_backup(str(backup), str(tmp_path / 'sidecar.gpg'), 'A' * 40)
    assert not (tmp_path / 'sidecar.gpg').exists()
