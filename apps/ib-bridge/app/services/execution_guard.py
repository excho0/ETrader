"""Durable execution guard and narrowly scoped pre-effect recovery."""
import fcntl
import hashlib
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISREG
from uuid import uuid4

from peewee import IntegrityError

from app.core.errors import TradingValidationError
from app.db import AuditEventRecord, database, dump_json

# path, DB identity, token, live lock fd, lock identity
_active: ContextVar[tuple[str, tuple[int, int], str, int, tuple[int, int]] | None] = ContextVar('execution_guard', default=None)


def _database_identity() -> tuple[str, tuple[int, int]]:
    name = database.database
    if not isinstance(name, str) or not name or name == ':memory:':
        raise TradingValidationError('A persistent SQLite database is required for execution')
    try:
        path = Path(name).resolve(strict=True)
        info = path.stat()
    except OSError as exc:
        raise TradingValidationError('Execution database is unavailable') from exc
    if not S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise TradingValidationError('Execution database identity is unsafe')
    return str(path), (info.st_dev, info.st_ino)


def _open_liveness_lock(path: str, *, create: bool) -> tuple[int, tuple[int, int]]:
    flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(path + '.execution.lock', flags, 0o600)
    except OSError as exc:
        raise TradingValidationError('Execution liveness lock is unavailable') from exc
    try:
        info = os.fstat(fd)
        linked = os.stat(path + '.execution.lock', follow_symlinks=False)
        identity = (info.st_dev, info.st_ino)
        if (not S_ISREG(info.st_mode) or info.st_nlink != 1
                or identity != (linked.st_dev, linked.st_ino)):
            raise TradingValidationError('Execution liveness lock identity is unsafe')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise TradingValidationError('Another execution owns the liveness lock') from exc
        return fd, identity
    except BaseException:
        os.close(fd)
        raise


def _lock_still_linked(path: str, fd: int, identity: tuple[int, int]) -> bool:
    try:
        opened, linked = os.fstat(fd), os.stat(path + '.execution.lock', follow_symlinks=False)
        return (S_ISREG(opened.st_mode) and opened.st_nlink == 1
                and (opened.st_dev, opened.st_ino) == identity == (linked.st_dev, linked.st_ino))
    except OSError:
        return False


def _guard_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:24]


def assert_owned() -> None:
    state = _active.get()
    if state is None:
        raise TradingValidationError('A durable execution guard is required')
    path, identity, token, fd, lock_id = state
    if _database_identity() != (path, identity):
        raise TradingValidationError('Execution database changed during operation')
    if not _lock_still_linked(path, fd, lock_id):
        raise TradingValidationError('Execution liveness lock identity changed')
    row = database.execute_sql('SELECT token, lock_device, lock_inode FROM execution_guard WHERE slot = 1').fetchone()
    if row is None or row != (token, str(lock_id[0]), str(lock_id[1])):
        raise TradingValidationError('Durable execution guard ownership was lost')


def mark_effect_possible() -> None:
    """Persist before every broker order/cancel call; never revert the phase."""
    assert_owned()
    state = _active.get()
    with database.atomic('IMMEDIATE'):
        if _database_identity() != (state[0], state[1]) or not _lock_still_linked(state[0], state[3], state[4]):
            raise TradingValidationError('Execution database or liveness lock changed')
        cursor = database.execute_sql("UPDATE execution_guard SET phase = 'effect_possible' "
                                      "WHERE slot = 1 AND token = ? AND lock_device = ? AND lock_inode = ? "
                                      "AND phase IN ('pre_effect', 'effect_possible')",
                                      (state[2], str(state[4][0]), str(state[4][1])))
        if cursor.rowcount != 1:
            raise TradingValidationError('Execution guard phase is invalid')


def status() -> dict[str, object]:
    _database_identity()
    row = database.execute_sql('SELECT token, operation, created_at, phase FROM execution_guard WHERE slot = 1').fetchone()
    pending = database.execute_sql("SELECT COUNT(*) FROM submission_intent WHERE state NOT IN ('completed', 'not_sent')").fetchone()[0]
    if row is None:
        return {'held': False, 'guard_id': None, 'operation': None, 'created_at': None, 'phase': None,
                'unresolved_intents': pending}
    return {'held': True, 'guard_id': _guard_id(row[0]), 'operation': row[1], 'created_at': row[2],
            'phase': row[3], 'unresolved_intents': pending}


def recover_pre_effect(expected_guard_id: str, actor: str) -> None:
    """Clear only a dead, proven pre-effect guard with no unresolved intents."""
    if not expected_guard_id or not actor or not actor.strip() or len(actor) > 128:
        raise TradingValidationError('Guard ID and operator label are required')
    path, identity = _database_identity()
    fd, lock_id = _open_liveness_lock(path, create=False)
    try:
        with database.atomic('IMMEDIATE'):
            if _database_identity() != (path, identity) or not _lock_still_linked(path, fd, lock_id):
                raise TradingValidationError('Execution database or liveness lock changed')
            row = database.execute_sql('SELECT token, operation, phase, lock_device, lock_inode FROM execution_guard WHERE slot = 1').fetchone()
            if row is None or _guard_id(row[0]) != expected_guard_id:
                raise TradingValidationError('Execution guard changed or is absent')
            if row[2] != 'pre_effect' or (row[3], row[4]) != (str(lock_id[0]), str(lock_id[1])):
                raise TradingValidationError('Guard cannot be proven safe for pre-effect recovery')
            pending = database.execute_sql("SELECT COUNT(*) FROM submission_intent WHERE state NOT IN ('completed', 'not_sent')").fetchone()[0]
            if pending:
                raise TradingValidationError('Unresolved submission intents block recovery')
            AuditEventRecord.insert(event_id=str(uuid4()), event_type='execution_guard_recovered_pre_effect',
                created_at=datetime.now(UTC), actor=actor, status='recovered',
                payload_json=dump_json({'guard_id': expected_guard_id, 'operation': row[1], 'actor_label': actor})).execute()
            cursor = database.execute_sql("DELETE FROM execution_guard WHERE slot = 1 AND token = ? AND phase = 'pre_effect'", (row[0],))
            if cursor.rowcount != 1:
                raise TradingValidationError('Execution guard changed during recovery')
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@contextmanager
def hold(operation: str):
    if _active.get() is not None:
        raise TradingValidationError('Nested execution guard is not allowed')
    path, identity = _database_identity()
    fd, lock_id = _open_liveness_lock(path, create=True)
    token = uuid4().hex
    try:
        try:
            with database.atomic('IMMEDIATE'):
                if _database_identity() != (path, identity) or not _lock_still_linked(path, fd, lock_id):
                    raise TradingValidationError('Execution database or liveness lock changed')
                database.execute_sql('INSERT INTO execution_guard (slot, token, operation, created_at, phase, lock_device, lock_inode) '
                                     "VALUES (1, ?, ?, ?, 'pre_effect', ?, ?)",
                                     (token, operation, datetime.now(UTC).isoformat(), str(lock_id[0]), str(lock_id[1])))
        except IntegrityError as exc:
            raise TradingValidationError('Another execution or unresolved guard blocks this operation') from exc
        context = _active.set((path, identity, token, fd, lock_id))
        failed = False
        try:
            yield
        except BaseException:
            failed = True
            raise
        finally:
            try:
                assert_owned()
                with database.atomic('IMMEDIATE'):
                    if _database_identity() != (path, identity) or not _lock_still_linked(path, fd, lock_id):
                        raise TradingValidationError('Execution database or liveness lock changed')
                    row = database.execute_sql('SELECT phase FROM execution_guard WHERE slot = 1 AND token = ?', (token,)).fetchone()
                    if row is None or row[0] not in {'pre_effect', 'effect_possible'}:
                        raise TradingValidationError('Execution guard phase is invalid')
                    unresolved = database.execute_sql(
                        "SELECT EXISTS(SELECT 1 FROM submission_intent WHERE state NOT IN ('completed', 'not_sent'))"
                    ).fetchone()[0]
                    # A normal return is not evidence that a pending broker effect resolved.
                    if row[0] == 'pre_effect' or (not failed and not unresolved):
                        cursor = database.execute_sql('DELETE FROM execution_guard WHERE slot = 1 AND token = ?', (token,))
                        if cursor.rowcount != 1:
                            raise TradingValidationError('Durable execution guard ownership was lost')
            finally:
                _active.reset(context)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
