import logging
from io import StringIO
import stat

import pytest

from app.core.logging import configure_logging


def test_broker_account_info_logs_are_disabled_even_at_debug_level(tmp_path):
    configure_logging("DEBUG", log_path=str(tmp_path / "bridge.log"))
    assert not logging.getLogger("ib_async.wrapper").isEnabledFor(logging.INFO)
    assert logging.getLogger("ib_async.wrapper").isEnabledFor(logging.WARNING)


def test_broker_errors_access_paths_and_tracebacks_do_not_leak(tmp_path, capsys):
    log_path = tmp_path / "privacy.log"
    configure_logging("DEBUG", log_path=str(log_path))
    account = "DU987654321"
    token = "secret_bearer_abcdefghijklmnopqrstuvwxyz"
    logging.getLogger("ib_async.wrapper").error("Error 321, reqId 17: account=%s token=%s", account, token)
    logging.getLogger("uvicorn.app.ib").warning("Broker error data=%s", token)
    logging.getLogger("uvicorn.app.trading").info("Quote requested for account %s", account)
    logging.getLogger("uvicorn.app.audit").info("order_submitted symbol=%s quantity=%s", account, 123)
    logging.getLogger("httpx").warning("request failed token=%s", token)
    try:
        raise RuntimeError(f"broker account {account} authorization {token}")
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("Request failed for %s", account)
    logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d',
        "192.0.2.25:1234", "GET", f"/account/{account}?token={token}", "1.1", 200)
    for handler in logging.getLogger("uvicorn").handlers:
        handler.flush()
    file_text = log_path.read_text()
    assert "IBKR error code 321" in file_text and "HTTP GET status=200" in file_text
    text = file_text + capsys.readouterr().err
    assert account not in text and token not in text and "192.0.2.25" not in text
    assert "IBKR error code 321" in text
    assert "order_submitted; details withheld" in text
    assert "HTTP GET status=200" in text


def test_privacy_filters_fail_closed_on_malformed_records():
    from app.core.logging import AccessPrivacyFilter, BrokerPrivacyFilter

    record = logging.LogRecord("ib_async.wrapper", logging.ERROR, "", 0, "bad %s %s", ("secret",), None)
    assert BrokerPrivacyFilter().filter(record)
    assert "secret" not in record.getMessage()
    access = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "secret path", (), None)
    assert AccessPrivacyFilter().filter(access)
    assert "secret" not in access.getMessage()


def test_account_summary_diagnostic_allows_only_exception_type():
    from app.core.logging import BrokerPrivacyFilter

    privacy = BrokerPrivacyFilter()
    safe = logging.LogRecord(
        "uvicorn.app.account_summary", logging.WARNING, "", 0,
        "Broker account summary observation failed "
        "(exception=%s, rows=%s, ended=%s, invalid=%s, broker_errors=%s)",
        ("RuntimeError", 0, False, False, 0), None,
    )
    assert privacy.filter(safe)
    expected = "Broker account summary observation failed (exception=RuntimeError, rows=0, ended=false, invalid=false, broker_errors=0)"
    assert safe.getMessage() == expected
    assert privacy.filter(safe)
    assert safe.getMessage() == expected

    malformed = logging.LogRecord(
        "uvicorn.app.account_summary", logging.WARNING, "", 0,
        "Broker account summary observation failed "
        "(exception=%s, rows=%s, ended=%s, invalid=%s, broker_errors=%s)",
        ("RuntimeError", 0, False, False, "private account detail"), None,
    )
    assert privacy.filter(malformed)
    assert malformed.getMessage() == "Sensitive diagnostic details withheld"


def test_database_sql_parameters_and_errors_are_not_logged_even_in_debug(tmp_path, capsys):
    from peewee import SqliteDatabase

    path = tmp_path / 'database-privacy.log'
    configure_logging('DEBUG', log_path=str(path))
    db_logger = logging.getLogger('peewee')
    account = 'DU_FAKE_ACCOUNT_12345'
    token = 'FAKE_TEST_SECRET_987654321'
    assert not db_logger.isEnabledFor(logging.DEBUG)
    db = SqliteDatabase(':memory:')
    try:
        db.execute_sql('SELECT ?', (account,))
        # Even if another component turns SQL debug logging back on, managed
        # handlers still redact the record instead of exposing its parameters.
        db_logger.setLevel(logging.DEBUG)
        db.execute_sql('SELECT ?', (token,))
        db_logger.warning('SQL warning for account %s', account)
        try:
            raise ValueError(f'{account} {token}')
        except ValueError:
            db_logger.exception('SQL failed for account %s', account)
        for handler in db_logger.handlers:
            handler.flush()
        output = path.read_text() + capsys.readouterr().err
        assert account not in output and token not in output
        assert 'SELECT ?' not in output and 'Traceback' not in output
        assert output.count('Database diagnostic details withheld') >= 2
    finally:
        db.close()
        db_logger.setLevel(logging.WARNING)


def test_forged_sanitized_markers_cannot_bypass_filters():
    from app.core.logging import AccessPrivacyFilter, BrokerPrivacyFilter

    record = logging.LogRecord('ib_async.wrapper', logging.ERROR, '', 0, 'secret %s', ('CANARY',), None)
    record._etrader_privacy_sanitized = True
    assert BrokerPrivacyFilter().filter(record)
    assert 'CANARY' not in record.getMessage()
    access = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, 'secret path CANARY', (), None)
    access._etrader_access_sanitized = True
    assert AccessPrivacyFilter().filter(access)
    assert 'CANARY' not in access.getMessage()


def test_malformed_access_method_is_safely_redacted():
    from app.core.logging import AccessPrivacyFilter
    record = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, 'ignored', ('client', [], 'CANARY', '1.1', 200), None)
    assert AccessPrivacyFilter().filter(record)
    assert 'CANARY' not in record.getMessage()
    assert 'UNKNOWN' in record.getMessage()


def test_framework_warnings_are_redacted(tmp_path):
    path = tmp_path / 'framework.log'
    configure_logging('DEBUG', log_path=str(path))
    logger = logging.getLogger('uvicorn.error')
    logger.warning('Broker warning PRIVATE_CANARY_987')
    for handler in logger.handlers:
        handler.flush()
    assert 'PRIVATE_CANARY_987' not in path.read_text()
    assert 'Sensitive diagnostic details withheld' in path.read_text()


def test_unclassified_application_loggers_are_redacted_by_default(tmp_path):
    path = tmp_path / 'application-logs.log'
    configure_logging('DEBUG', log_path=str(path))
    for name in ('uvicorn.app.lifecycle', 'uvicorn.app.mcp', 'uvicorn.app.future_feature'):
        logging.getLogger(name).warning('private payload CANARY_%s', name.rsplit('.', 1)[-1])
    for handler in logging.getLogger('uvicorn.app').handlers:
        handler.flush()
    output = path.read_text()
    assert 'CANARY_' not in output
    assert output.count('Sensitive diagnostic details withheld') == 3


def test_unclassified_third_party_loggers_are_redacted_from_stream_and_file(tmp_path, capsys):
    path = tmp_path / 'third-party.log'
    configure_logging('DEBUG', log_path=str(path))
    marker = 'PRIVATE_DEPENDENCY_CANARY_897'
    try:
        raise RuntimeError(marker)
    except RuntimeError:
        logging.getLogger('unreviewed_dependency.transport').exception('payload=%s', marker)
    for handler in logging.getLogger().handlers:
        handler.flush()
    text = path.read_text() + capsys.readouterr().err
    assert marker not in text
    assert 'Unclassified diagnostic details withheld' in text
    assert 'RuntimeError' not in text


@pytest.mark.parametrize("created_before_config", [True, False])
def test_private_non_propagating_handler_receives_only_redacted_records(
    created_before_config, tmp_path
):
    name = "private_handler.before_config" if created_before_config else "private_handler.after_config"
    output = StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(logging.Formatter("%(message)s account=%(account_id)s request=%(request_line)s"))
    logger = logging.getLogger(name) if created_before_config else None
    previous_handlers = logger.handlers[:] if logger is not None else []
    previous_propagate = logger.propagate if logger is not None else True
    if logger is not None:
        logger.handlers[:] = [handler]
        logger.propagate = False
    account = "DU_PRIVATE_HANDLER_ACCOUNT_98765"
    token = "PRIVATE_HANDLER_TOKEN_abcdefghijklmnopqrstuvwxyz"
    request = f"GET /account/{account}?token={token}"
    try:
        if not created_before_config:
            logger = logging.getLogger(name)
            logger.handlers[:] = [handler]
            logger.propagate = False
        configure_logging("DEBUG", log_path=str(tmp_path / f"{name.rsplit('.', 1)[-1]}.log"))
        logger.error(
            "untrusted dependency payload %s",
            token,
            extra={"account_id": account, "request_line": request},
        )
        handler.flush()
        rendered = output.getvalue()
        assert account not in rendered
        assert token not in rendered
        assert "/account/" not in rendered
        assert "Unclassified diagnostic details withheld" in rendered
        assert "account=<withheld> request=<withheld>" in rendered
    finally:
        handler.close()
        if logger is not None:
            logger.handlers[:] = previous_handlers
            logger.propagate = previous_propagate


def test_log_directory_files_and_rotations_are_private(tmp_path):
    path = tmp_path / 'private-logs' / 'bridge.log'
    configure_logging('DEBUG', log_path=str(path), max_bytes=100, backup_count=2)
    logger = logging.getLogger('uvicorn.app.trading')
    for index in range(20):
        logger.info('private log rotation record %s', index)
    for handler in logging.getLogger('uvicorn').handlers:
        handler.flush()
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    log_files = [path, *(path.parent / f'{path.name}.{index}' for index in range(1, 3))]
    existing = [candidate for candidate in log_files if candidate.exists()]
    assert len(existing) >= 2
    assert all(stat.S_IMODE(candidate.stat().st_mode) == 0o600 for candidate in existing)


def test_log_file_symlink_is_rejected(tmp_path):
    target = tmp_path / 'target.log'
    target.write_text('do not follow')
    path = tmp_path / 'bridge.log'
    path.symlink_to(target)
    with pytest.raises(OSError):
        configure_logging('INFO', log_path=str(path))


@pytest.mark.parametrize('name', ['../outside.log', 'nested/bridge.log', '..', ''])
def test_log_file_name_cannot_escape_log_directory(name):
    from pydantic import ValidationError

    from app.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(_env_file=None, log_file_name=name)
