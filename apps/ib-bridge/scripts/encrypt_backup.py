"""Encrypt a quarantined bridge backup for an explicitly selected OpenPGP key."""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
from pathlib import Path


class EncryptionError(Exception):
    pass


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def encrypt_backup(source: str, destination: str, recipient: str, *, gpg_home: str | None = None) -> None:
    if not re.fullmatch(r'(?:[0-9A-Fa-f]{40}|[0-9A-Fa-f]{64})', recipient):
        raise EncryptionError('Recipient must be a full OpenPGP fingerprint')
    source_path = Path(source).absolute()
    destination_path = Path(destination).absolute()
    temp_name = ''
    try:
        info = source_path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise EncryptionError('Source must be a regular, singly linked file')
        if os.path.lexists(destination_path):
            raise EncryptionError('Destination already exists')
        if any(os.path.lexists(str(source_path) + suffix) for suffix in ('-wal', '-shm', '-journal')):
            raise EncryptionError('Source has SQLite sidecars; use a completed standalone backup')
        with sqlite3.connect(source_path.as_uri() + '?mode=ro', uri=True) as db:
            if db.execute('PRAGMA journal_mode').fetchone() != ('delete',):
                raise EncryptionError('Source must be a standalone backup in DELETE journal mode')
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise EncryptionError('Source failed SQLite integrity check')
            guard = db.execute('SELECT phase, lock_device, lock_inode FROM execution_guard WHERE slot=1').fetchone()
            marker = db.execute("SELECT count(*) FROM etrader_backup_info WHERE quarantine='broker_reconciliation_required'").fetchone()
            if guard != ('unknown', None, None) or not marker or marker[0] < 1:
                raise EncryptionError('Source is not a quarantined bridge backup')
        original_digest = _digest(source_path)
        parent = destination_path.parent.resolve(strict=True)
        target = parent / destination_path.name
        fd, temp_name = tempfile.mkstemp(prefix='.etrader-encrypted-', suffix='.gpg', dir=parent)
        args = ['gpg', '--no-options', '--batch', '--no-tty', '--no-auto-key-retrieve', '--trust-model', 'always',
                '--encrypt', '--recipient', recipient.upper()]
        env = os.environ.copy()
        if gpg_home is not None:
            env['GNUPGHOME'] = gpg_home
        with os.fdopen(fd, 'wb') as output, source_path.open('rb') as input_file:
            result = subprocess.run(args, stdin=input_file, stdout=output, stderr=subprocess.DEVNULL,
                                    env=env, timeout=120, check=False)
            output.flush()
            os.fsync(output.fileno())
        if result.returncode != 0 or os.stat(temp_name).st_size == 0:
            raise EncryptionError('OpenPGP encryption failed; verify the recipient encryption key')
        after = source_path.lstat()
        if ((after.st_dev, after.st_ino, after.st_nlink, after.st_size, after.st_mtime_ns)
                != (info.st_dev, info.st_ino, 1, info.st_size, info.st_mtime_ns)
                or _digest(source_path) != original_digest):
            raise EncryptionError('Source changed during encryption')
        os.link(temp_name, target, follow_symlinks=False)
        os.unlink(temp_name)
        temp_name = ''
        directory_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise EncryptionError('Backup encryption could not be completed safely') from exc
    finally:
        if temp_name:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', help='Quarantined standalone SQLite backup')
    parser.add_argument('destination', help='New encrypted output; must not exist')
    parser.add_argument('--recipient', required=True, help='Full fingerprint of an encryption-capable OpenPGP key')
    args = parser.parse_args()
    try:
        encrypt_backup(args.source, args.destination, args.recipient)
    except EncryptionError as exc:
        parser.exit(1, f'Encryption failed: {exc}\n')
    print('Encrypted backup created. Keep the private key and recovery instructions separate and test restoration.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
