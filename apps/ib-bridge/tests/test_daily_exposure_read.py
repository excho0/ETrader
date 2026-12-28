from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.risk.daily_ledger import DailyExposureLedger
from app.services.trading import TradingService


def setup(tmp_path):
    path = str(tmp_path / "paper.sqlite")
    ledger = DailyExposureLedger(path, broker_mode="paper")
    ledger.configure("DU1", "USD", "America/New_York")
    ledger.reserve("DU1", "r1", "10", "100", datetime.now(UTC))
    ledger.record_fill("DU1", "e1", "r1", "2", datetime.now(UTC))
    svc = TradingService(Settings(env="test", daily_exposure_ledger_path_paper=path))
    broker = SimpleNamespace(ib=object(), connected_mode="paper", _session_generation=1)
    broker.is_connected = lambda: True
    async def accounts():
        return ["DU1"]
    broker.managed_accounts = accounts
    svc._client = broker
    return svc, broker


async def test_daily_read_is_account_bound_and_non_authorizing(tmp_path):
    svc, _ = setup(tmp_path)
    result = await svc.get_daily_exposure_read()
    assert result.currency == "USD" and result.reserved_micros == 10_000_000
    assert result.filled_micros == 2_000_000
    assert not result.reconciled and not result.authorizes_execution
    assert "DU1" not in result.model_dump_json()
    with pytest.raises(TradingValidationError):
        await svc.get_daily_exposure_read("DU2")


async def test_daily_read_rejects_missing_ledger_without_creating_it(tmp_path):
    svc, _ = setup(tmp_path)
    missing = tmp_path / "missing.sqlite"
    svc._settings.daily_exposure_ledger_path_paper = str(missing)
    with pytest.raises(TradingValidationError, match="ledger"):
        await svc.get_daily_exposure_read()
    assert not missing.exists()


async def test_daily_read_rejects_session_change(tmp_path):
    svc, broker = setup(tmp_path)
    calls = 0
    async def accounts():
        nonlocal calls
        calls += 1
        if calls == 2:
            broker._session_generation += 1
        return ["DU1"]
    broker.managed_accounts = accounts
    with pytest.raises(TradingValidationError, match="session changed"):
        await svc.get_daily_exposure_read()


async def test_daily_read_sanitizes_corrupt_sqlite_error(tmp_path):
    svc, _ = setup(tmp_path)
    broken = tmp_path / "broken.sqlite"
    broken.write_bytes(b"not a sqlite database")
    broken.chmod(0o600)
    svc._settings.daily_exposure_ledger_path_paper = str(broken)
    with pytest.raises(TradingValidationError, match="ledger is unavailable") as caught:
        await svc.get_daily_exposure_read()
    assert str(broken) not in str(caught.value)


async def test_daily_read_reports_local_attribution_gaps(tmp_path):
    svc, _ = setup(tmp_path)
    ledger = DailyExposureLedger(str(tmp_path / "paper.sqlite"), broker_mode="paper")
    ledger.record_fill("DU1", "external", None, "3", datetime.now(UTC))
    ledger.record_fill("DU1", "unknown", "missing", "1", datetime.now(UTC))
    result = await svc.get_daily_exposure_read()
    assert result.reservation_audit.linked_reservation_count == 1
    assert result.reservation_audit.unlinked_fill_count == 1
    assert result.reservation_audit.unknown_request_fill_count == 1
    assert not result.reservation_audit.reconciled
    assert not result.authorizes_execution
    assert "DU1" not in result.model_dump_json()
