import logging
import os
import re
import stat
from logging.config import dictConfig
from logging.handlers import RotatingFileHandler
from pathlib import Path


_STANDARD_LOG_RECORD_ATTRIBUTES = frozenset(
    logging.LogRecord("", logging.INFO, "", 0, "", (), None).__dict__
)


class PrivateRotatingFileHandler(RotatingFileHandler):
    """Write logs through no-follow, owner-only file descriptors."""

    def _open(self):
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
        fd = os.open(self.baseFilename, flags, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1):
                raise PermissionError("Log file ownership or identity is unsafe")
            os.fchmod(fd, 0o600)
            return os.fdopen(fd, self.mode, encoding=self.encoding, errors=self.errors)
        except BaseException:
            os.close(fd)
            raise

    def doRollover(self):
        super().doRollover()
        for index in range(1, self.backupCount + 1):
            path = Path(f"{self.baseFilename}.{index}")
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                raise PermissionError("Rotated log ownership or identity is unsafe")
            os.chmod(path, 0o600, follow_symlinks=False)


def _prepare_private_log_path(log_path: str, backup_count: int) -> str:
    path = Path(log_path).absolute()
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise PermissionError("Log directory ownership or type is unsafe")
    if stat.S_IMODE(info.st_mode) & 0o077:
        os.chmod(parent, 0o700, follow_symlinks=False)
    for index in range(backup_count + 1):
        candidate = path if index == 0 else Path(f"{path}.{index}")
        try:
            file_info = candidate.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(file_info.st_mode) or file_info.st_uid != os.geteuid()
                or file_info.st_nlink != 1):
            raise PermissionError("Log file ownership or identity is unsafe")
        os.chmod(candidate, 0o600, follow_symlinks=False)
    return str(path)


class SuppressHealthAccessFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        request_line = getattr(record, "request_line", "")
        if isinstance(request_line, str) and (
            "/api/v1/health" in request_line or "/mcp" in request_line
        ):
            return False
        return True


class BrokerPrivacyFilter(logging.Filter):
    """Keep selected diagnostic categories without raw broker data or tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        name = record.name
        library = name == "ib_async" or name.startswith("ib_async.")
        database = name == "peewee" or name.startswith("peewee.")
        transport = name in {"httpx", "httpcore", "mcp"} or name.startswith(("httpx.", "httpcore.", "mcp."))
        broker = name == "uvicorn.app.ib" or name.startswith("uvicorn.app.ib.")
        trading = name == "uvicorn.app.trading" or name.startswith("uvicorn.app.trading.")
        audit = name.startswith("uvicorn.app.audit")
        application = name == "uvicorn.app" or name.startswith("uvicorn.app.")
        framework_error = name in {"uvicorn", "uvicorn.error", "asyncio"} and record.levelno >= logging.WARNING
        if not (library or database or transport or broker or trading or audit or application or framework_error):
            # New or third-party loggers are untrusted by default. Keep the
            # event and severity, but never pass arbitrary dependency payloads.
            record.msg = "Unclassified diagnostic details withheld"
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
            return True

        safe_message = "Sensitive diagnostic details withheld"
        if library:
            # The library's standard error format starts with a numeric error
            # code; do not emit the following broker-supplied text or contract.
            try:
                message = record.getMessage()
            except Exception:
                message = ""
            match = (re.match(r"^(?:Error|Warning) ([0-9]{1,6}), reqId -?[0-9]{1,10}:", message)
                     or re.fullmatch(r"IBKR error code ([0-9]{1,6}); details withheld", message))
            safe_message = f"IBKR error code {match.group(1)}; details withheld" if match else "IBKR diagnostic details withheld"
        elif database:
            safe_message = "Database diagnostic details withheld"
        elif audit:
            template = record.msg if isinstance(record.msg, str) else ""
            event = next((event for event in ("order_submitted", "order_canceled", "orders_canceled_all",
                          "order_replaced", "policy_block") if template.startswith(event)), "audit_event")
            safe_message = f"{event}; details withheld"
        elif name == "uvicorn.app.account_summary":
            # This exact diagnostic is emitted with a built-in exception
            # class name only. Keep that bounded signal and redact every other
            # account-summary message as usual.
            template = (
                "Broker account summary observation failed "
                "(exception=%s, rows=%s, ended=%s, invalid=%s, broker_errors=%s)"
            )
            if record.msg == template:
                args = record.args
                if (isinstance(args, tuple) and len(args) == 5
                        and isinstance(args[0], str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", args[0])
                        and isinstance(args[1], int) and not isinstance(args[1], bool) and 0 <= args[1] <= 2048
                        and isinstance(args[2], bool) and isinstance(args[3], bool)
                        and isinstance(args[4], int) and not isinstance(args[4], bool) and args[4] in (0, 1)):
                    safe_message = (
                        f"Broker account summary observation failed (exception={args[0]}, rows={args[1]}, "
                        f"ended={str(args[2]).lower()}, invalid={str(args[3]).lower()}, broker_errors={args[4]})"
                    )
            elif (isinstance(record.msg, str)
                  and re.fullmatch(
                      r"Broker account summary observation failed \(exception=[A-Za-z][A-Za-z0-9_]{0,63}, "
                      r"rows=[0-9]{1,4}, ended=(?:true|false), invalid=(?:true|false), broker_errors=[01]\)",
                      record.msg,
                  )):
                # Logger and handler privacy filters both run, so the safe
                # final form must remain safe when a second filter sees it.
                safe_message = record.msg
        record.msg = safe_message
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


class AccessPrivacyFilter(logging.Filter):
    """Access logs must not contain URLs, query strings or client addresses."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(record.msg, str) and record.msg == "HTTP %s status=%s" and isinstance(args, tuple) and len(args) == 2:
            method, status = args
        else:
            method = args[1] if isinstance(args, tuple) and len(args) == 5 else None
            status = args[4] if isinstance(args, tuple) and len(args) == 5 else None
        method = method if isinstance(method, str) and method in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"} else "UNKNOWN"
        status = status if isinstance(status, int) and 100 <= status <= 599 else "unknown"
        record.msg = "HTTP %s status=%s"
        record.args = (method, status)
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


class FilePrivacyFilter(logging.Filter):
    """Apply the right redaction policy to one shared rotating file handler."""

    def __init__(self) -> None:
        super().__init__()
        self.access_suppression = SuppressHealthAccessFilter()
        self.access_privacy = AccessPrivacyFilter()
        self.broker_privacy = BrokerPrivacyFilter()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access":
            return self.access_suppression.filter(record) and self.access_privacy.filter(record)
        return self.broker_privacy.filter(record)


class LoggerPrivacyFilter(logging.Filter):
    """Sanitize records before any handler, including private dependency handlers."""

    def __init__(self) -> None:
        super().__init__()
        self.access_suppression = SuppressHealthAccessFilter()
        self.access_privacy = AccessPrivacyFilter()
        self.broker_privacy = BrokerPrivacyFilter()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access":
            if not self.access_suppression.filter(record):
                return False
            allowed = self.access_privacy.filter(record)
        else:
            allowed = self.broker_privacy.filter(record)
        if not allowed:
            return False

        # `extra` fields are merged into the record before Logger.handle runs.
        # Private formatters must not be able to expose them after message
        # redaction, so retain their keys but replace their values.
        for name in tuple(record.__dict__):
            if name not in _STANDARD_LOG_RECORD_ATTRIBUTES:
                setattr(record, name, "<withheld>")
        return True


_LOGGER_PRIVACY_FILTER = LoggerPrivacyFilter()


def _install_logger_privacy_boundary() -> None:
    """Redact in Logger.handle so non-propagating private handlers are covered."""
    logger_class = logging.getLoggerClass()
    if not getattr(logger_class, "_etrader_privacy_logger_class", False):
        class ETraderPrivacyLogger(logger_class):
            _etrader_privacy_logger_class = True

            def __init__(self, name: str, level: int = logging.NOTSET) -> None:
                super().__init__(name, level)
                self.addFilter(_LOGGER_PRIVACY_FILTER)

        logging.setLoggerClass(ETraderPrivacyLogger)

    # Loggers imported before app startup already exist. Logger filters run
    # before callHandlers, including handlers on loggers with propagation off.
    logging.root.addFilter(_LOGGER_PRIVACY_FILTER)
    for logger in logging.root.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.addFilter(_LOGGER_PRIVACY_FILTER)


def configure_logging(
    level: str,
    *,
    log_path: str | None = None,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
) -> None:
    _install_logger_privacy_boundary()
    normalized_level = getattr(logging, level.upper(), logging.INFO)
    handlers: dict[str, dict[str, object]] = {
        "default": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
            "filters": ["broker_privacy"],
        },
        "access": {
            "class": "logging.StreamHandler",
            "formatter": "uvicorn_access",
            "filters": ["suppress_health_access", "access_privacy"],
        },
    }

    root_handlers = ["default"]
    uvicorn_access_handlers = ["access"]

    if log_path is not None:
        log_path = _prepare_private_log_path(log_path, backup_count)
        handlers["file"] = {
            "class": "app.core.logging.PrivateRotatingFileHandler",
            "formatter": "plain",
            "filename": log_path,
            "maxBytes": max_bytes,
            "backupCount": backup_count,
            "encoding": "utf-8",
            "filters": ["file_privacy"],
        }
        root_handlers.append("file")
        uvicorn_access_handlers.append("file")

    dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "standard": {
                    "()": "uvicorn.logging.DefaultFormatter",
                    "fmt": "%(levelprefix)s | %(name)s | %(message)s",
                    "use_colors": True,
                },
                "plain": {
                    "format": "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
                },
                "uvicorn_access": {
                    "format": "%(levelname)s | %(name)s | %(message)s",
                },
            },
            "handlers": handlers,
            "filters": {
                "suppress_health_access": {
                    "()": SuppressHealthAccessFilter,
                },
                "broker_privacy": {"()": BrokerPrivacyFilter},
                "access_privacy": {"()": AccessPrivacyFilter},
                "file_privacy": {"()": FilePrivacyFilter},
            },
            "root": {
                "level": normalized_level,
                "handlers": root_handlers,
            },
            "loggers": {
                "uvicorn": {
                    "level": "INFO",
                    "handlers": root_handlers,
                    "propagate": False,
                },
                "uvicorn.error": {
                    "level": "INFO",
                    "handlers": root_handlers,
                    "propagate": False,
                },
                "uvicorn.access": {
                    "level": "INFO",
                    "handlers": uvicorn_access_handlers,
                    "propagate": False,
                },
                "ib_async": {
                    # IB's INFO callbacks log complete positions, accounts and
                    # portfolio values. Keep broker warnings and errors, while
                    # suppressing routine account payloads even in debug mode.
                    "level": "WARNING",
                    "handlers": root_handlers,
                    "propagate": False,
                },
                "peewee": {
                    # Debug records include SQL and bound account/order data.
                    "level": "WARNING",
                    "handlers": root_handlers,
                    "propagate": False,
                },
                "uvicorn.app": {
                    "level": normalized_level,
                    "handlers": root_handlers,
                    "propagate": False,
                },
            },
        }
    )
