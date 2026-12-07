import logging

from app.core.logging import configure_logging


def test_broker_account_info_logs_are_disabled_even_at_debug_level(tmp_path):
    configure_logging("DEBUG", log_path=str(tmp_path / "bridge.log"))
    assert not logging.getLogger("ib_async.wrapper").isEnabledFor(logging.INFO)
    assert logging.getLogger("ib_async.wrapper").isEnabledFor(logging.WARNING)
