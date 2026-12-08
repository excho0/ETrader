import logging
import re
from logging.config import dictConfig
from pathlib import Path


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
        framework_error = name in {"uvicorn", "uvicorn.error", "asyncio"} and record.levelno >= logging.WARNING
        if not (library or database or transport or broker or trading or audit or framework_error):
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


def configure_logging(
    level: str,
    *,
    log_path: str | None = None,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
) -> None:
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
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        handlers["file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "formatter": "plain",
            "filename": log_path,
            "maxBytes": max_bytes,
            "backupCount": backup_count,
            "encoding": "utf-8",
            "filters": ["broker_privacy"],
        }
        handlers["access_file"] = {
            "class": "logging.handlers.RotatingFileHandler",
            "formatter": "access_plain",
            "filename": log_path,
            "maxBytes": max_bytes,
            "backupCount": backup_count,
            "encoding": "utf-8",
            "filters": ["suppress_health_access", "access_privacy"],
        }
        root_handlers.append("file")
        uvicorn_access_handlers.append("access_file")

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
                "access_plain": {
                    "format": "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
                },
            },
            "handlers": handlers,
            "filters": {
                "suppress_health_access": {
                    "()": SuppressHealthAccessFilter,
                },
                "broker_privacy": {"()": BrokerPrivacyFilter},
                "access_privacy": {"()": AccessPrivacyFilter},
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
