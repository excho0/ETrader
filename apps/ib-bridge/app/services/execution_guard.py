"""Durable cooperative execution guard for processes sharing one SQLite DB."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISREG
from uuid import uuid4

from peewee import IntegrityError

from app.core.errors import TradingValidationError
from app.db import database

_active: ContextVar[tuple[str, tuple[int, int], str] | None] = ContextVar('execution_guard', default=None)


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


def assert_owned() -> None:
    state = _active.get()
    if state is None:
        raise TradingValidationError('A durable execution guard is required')
    path, identity, token = state
    if _database_identity() != (path, identity):
        raise TradingValidationError('Execution database changed during operation')
    row = database.execute_sql('SELECT token FROM execution_guard WHERE slot = 1').fetchone()
    if row is None or row[0] != token:
        raise TradingValidationError('Durable execution guard ownership was lost')


@contextmanager
def hold(operation: str):
    if _active.get() is not None:
        raise TradingValidationError('Nested execution guard is not allowed')
    path, identity = _database_identity()
    token = uuid4().hex
    try:
        with database.atomic('IMMEDIATE'):
            database.execute_sql('INSERT INTO execution_guard (slot, token, operation, created_at) VALUES (1, ?, ?, ?)',
                                 (token, operation, datetime.now(UTC).isoformat()))
    except IntegrityError as exc:
        raise TradingValidationError('Another execution or unresolved guard blocks this operation') from exc
    context = _active.set((path, identity, token))
    try:
        yield
    finally:
        try:
            assert_owned()
            with database.atomic('IMMEDIATE'):
                cursor = database.execute_sql('DELETE FROM execution_guard WHERE slot = 1 AND token = ?', (token,))
                if cursor.rowcount != 1:
                    raise TradingValidationError('Durable execution guard ownership was lost')
        finally:
            _active.reset(context)
