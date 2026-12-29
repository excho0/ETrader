from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from app.services.risk.daily_ledger import DailyExposureLedger, LedgerError


@pytest.fixture
def ledger(tmp_path):
    result = DailyExposureLedger(str(tmp_path / "exposure.sqlite"), broker_mode='paper')
    result.configure("DU1", "USD", "America/New_York")
    return result


def test_partial_fills_are_conservative_and_survive_restart(ledger):
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    ledger.reserve("DU1", "request-1", "100.00", "200", now)
    ledger.record_fill("DU1", "exec-1", "request-1", "40", now)
    ledger.record_fill("DU1", "exec-1", "request-1", "40", now)
    snapshot = DailyExposureLedger(ledger.path, broker_mode='paper').snapshot("DU1", now)
    assert snapshot["reserved_micros"] == 100_000_000
    assert snapshot["filled_micros"] == 40_000_000
    assert snapshot["reconciled"] is False and snapshot["authorizes_execution"] is False and snapshot["authorizes_live_execution"] is False
    with pytest.raises(LedgerError):
        ledger.reserve("DU1", "request-2", "61", "200", now)
    ledger.confirm_terminal("DU1", "request-1", "cancelled", now)
    # Cancellation alone does not prove all fills have arrived.
    with pytest.raises(LedgerError):
        ledger.reserve("DU1", "request-2", "160", "200", now)
    assert ledger.snapshot("DU1", now)["filled_micros"] == 40_000_000
    with pytest.raises(LedgerError):
        ledger.reserve("DU1", "request-1", "100", "200", now)


def test_atomic_reservations_across_process_style_connections(ledger):
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    def reserve(i):
        try:
            DailyExposureLedger(ledger.path, broker_mode='paper').reserve("DU1", f"request-{i}", "30", "100", now)
            return True
        except LedgerError:
            return False
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(reserve, range(10)))
    assert sum(results) == 3
    assert ledger.snapshot("DU1", now)["reserved_micros"] == 90_000_000


def test_account_and_execution_id_are_scoped_and_corrections_fail_closed(ledger):
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    ledger.configure("DU2", "ILS", "Asia/Jerusalem")
    ledger.record_fill("DU1", "external-exec", None, "100", now)
    ledger.record_fill("DU2", "external-exec", None, "20", now)
    assert ledger.snapshot("DU2", now)["filled_micros"] == 20_000_000
    with pytest.raises(LedgerError):
        ledger.record_fill("DU1", "external-exec", None, "101", now)
    with pytest.raises(LedgerError):
        ledger.configure("DU1", "ILS", "America/New_York")


def test_trading_day_rollover_retains_open_reservations(ledger):
    before = datetime(2026, 12, 8, 4, 59, tzinfo=UTC)
    after = before + timedelta(minutes=2)
    ledger.reserve("DU1", "overnight", "80", "100", before)
    ledger.record_fill("DU1", "yesterday", "overnight", "10", before)
    assert ledger.snapshot("DU1", before)["trading_day"] == "2026-12-07"
    next_day = ledger.snapshot("DU1", after)
    assert next_day["trading_day"] == "2026-12-08"
    assert next_day["reserved_micros"] == 80_000_000 and next_day["filled_micros"] == 0
    with pytest.raises(LedgerError):
        ledger.reserve("DU1", "next-day", "21", "100", after)


@pytest.mark.parametrize("amount", ["0", "-1", "NaN", "Infinity", "0.0000001", "not-a-number",
                                      "0.0000009999999999999999999999999999999", "1e1000000"])
def test_invalid_amount_is_rejected(ledger, amount):
    with pytest.raises(LedgerError):
        ledger.reserve("DU1", "bad", amount, "100", datetime.now(UTC))


def test_invalid_or_conflicting_terminal_updates_rejected(ledger):
    now = datetime.now(UTC)
    ledger.reserve("DU1", "r", "10", "100", now)
    with pytest.raises(LedgerError):
        ledger.confirm_terminal("DU1", "r", "pending_cancel", now)
    ledger.confirm_terminal("DU1", "r", "filled", now)
    with pytest.raises(LedgerError):
        ledger.confirm_terminal("DU1", "r", "cancelled", now)
    with pytest.raises(LedgerError):
        ledger.snapshot("DU1", datetime.now())


def test_batch_replay_is_idempotent_and_scoped_to_account(ledger):
    from app.services.risk.daily_ledger import ExposureFill
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    batch = [ExposureFill('broker-a.01', None, '12', now), ExposureFill('broker-b.01', 'r1', '8', now)]
    ledger.record_fills('DU1', batch)
    DailyExposureLedger(ledger.path, broker_mode='paper').record_fills('DU1', batch)
    assert ledger.snapshot('DU1', now)['filled_micros'] == 20_000_000
    ledger.configure('DU2', 'USD', 'America/New_York')
    ledger.record_fills('DU2', [ExposureFill('broker-a.02', None, '7', now)])
    assert ledger.snapshot('DU2', now)['filled_micros'] == 7_000_000


def test_conflicting_batch_rolls_back_all_earlier_rows(ledger):
    from app.services.risk.daily_ledger import ExposureFill
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    ledger.record_fill('DU1', 'old.01', None, '10', now)
    with pytest.raises(LedgerError, match='corrections'):
        ledger.record_fills('DU1', [ExposureFill('new.01', None, '5', now), ExposureFill('old.02', None, '11', now)])
    assert ledger.snapshot('DU1', now)['filled_micros'] == 10_000_000
    with pytest.raises(LedgerError, match='different details'):
        ledger.record_fills('DU1', [ExposureFill('new.01', None, '5', now), ExposureFill('old.01', None, '11', now)])
    assert ledger.snapshot('DU1', now)['filled_micros'] == 10_000_000


def test_corrections_in_same_batch_and_single_fill_fail_closed(ledger):
    from app.services.risk.daily_ledger import ExposureFill
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    with pytest.raises(LedgerError, match='corrections'):
        ledger.record_fills('DU1', [ExposureFill('a.01', None, '4', now), ExposureFill('a.02', None, '6', now)])
    assert ledger.snapshot('DU1', now)['filled_micros'] == 0
    ledger.record_fill('DU1', 'a.01', None, '4', now)
    with pytest.raises(LedgerError, match='corrections'):
        ledger.record_fill('DU1', 'a.02', None, '6', now)
    assert ledger.snapshot('DU1', now)['filled_micros'] == 4_000_000


def test_bad_timestamp_and_invalid_batch_leave_no_partial_records(ledger):
    from app.services.risk.daily_ledger import ExposureFill
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    with pytest.raises(LedgerError, match='timezone-aware'):
        ledger.record_fills('DU1', [ExposureFill('good.01', None, '4', now), ExposureFill('bad.01', None, '2', datetime(2026, 12, 7))])
    assert ledger.snapshot('DU1', now)['filled_micros'] == 0
    with pytest.raises(LedgerError, match='bounded list'):
        ledger.record_fills('DU1', [ExposureFill('a', None, '1', now)] * 2001)


def test_concurrent_duplicate_batches_are_recorded_once(ledger):
    from app.services.risk.daily_ledger import ExposureFill
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    batch = [ExposureFill('a.01', None, '4', now), ExposureFill('b.01', None, '6', now)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: DailyExposureLedger(ledger.path, broker_mode='paper').record_fills('DU1', batch), range(4)))
    result = ledger.snapshot('DU1', now)
    assert result['filled_micros'] == 10_000_000
    assert result['reconciled'] is False and result['authorizes_live_execution'] is False


def test_legacy_conflicting_corrections_block_further_ingestion(ledger):
    import sqlite3
    from app.services.risk.daily_ledger import ExposureFill
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    ledger.record_fill('DU1', 'legacy.01', None, '4', now)
    with sqlite3.connect(ledger.path) as db:
        db.execute('INSERT INTO exposure_fill VALUES (?, ?, ?, ?, ?, ?)',
                   ('DU1', 'legacy.02', None, '2026-12-07', 6_000_000, now.isoformat()))
    with pytest.raises(LedgerError, match='corrections'):
        ledger.record_fills('DU1', [ExposureFill('other.01', None, '3', now)])
    assert ledger.snapshot('DU1', now)['filled_micros'] == 10_000_000
    assert ledger.snapshot('DU1', now)['reconciled'] is False


def test_totals_remain_exact_above_sqlite_integer_limit(ledger):
    now = datetime(2026, 12, 7, 17, tzinfo=UTC)
    ledger.record_fill("DU1", "large-a", None, "9000000000000", now)
    ledger.record_fill("DU1", "large-b", None, "9000000000000", now)
    snapshot = ledger.snapshot("DU1", now)
    assert snapshot["filled_micros"] == 18_000_000_000_000_000_000
    with pytest.raises(LedgerError, match="limit exceeded"):
        ledger.reserve("DU1", "new", "1", "9000000000000", now)


def test_pair_reservation_is_atomic_bound_and_survives_restart(ledger):
    now = datetime.now(UTC)
    fingerprint = "a" * 64
    ledger.reserve_pair("DU1", "pair", ("30", "40"), "100", now, fingerprint=fingerprint)
    reopened = DailyExposureLedger(ledger.path, broker_mode="paper")
    reopened.reserve_pair("DU1", "pair", ("30", "40"), "100", now, fingerprint=fingerprint)
    assert reopened.snapshot("DU1", now)["reserved_micros"] == 70_000_000
    for amounts, digest in [(("40", "30"), fingerprint), (("30", "40"), "b" * 64)]:
        with pytest.raises(LedgerError):
            reopened.reserve_pair("DU1", "pair", amounts, "100", now, fingerprint=digest)
    with pytest.raises(LedgerError):
        reopened.reserve_pair("DU1", "other", ("20", "20"), "100", now, fingerprint=fingerprint)
    assert reopened.snapshot("DU1", now)["reserved_micros"] == 70_000_000


def test_pair_cannot_reuse_single_reservation(ledger):
    now = datetime.now(UTC)
    ledger.reserve("DU1", "single", "20", "100", now)
    with pytest.raises(LedgerError):
        ledger.reserve_pair("DU1", "single", ("10", "10"), "100", now, fingerprint="a" * 64)


def test_concurrent_pairs_share_daily_limit(ledger):
    now = datetime.now(UTC)
    def reserve(i):
        try:
            DailyExposureLedger(ledger.path, broker_mode="paper").reserve_pair(
                "DU1", f"pair-{i}", ("20", "20"), "100", now, fingerprint="a" * 64)
            return True
        except LedgerError:
            return False
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(reserve, range(8))) == 2
    assert ledger.snapshot("DU1", now)["reserved_micros"] == 80_000_000


def test_single_cannot_reuse_pair_reservation(ledger):
    now = datetime.now(UTC)
    ledger.reserve_pair("DU1", "pair", ("10", "10"), "100", now, fingerprint="a" * 64)
    with pytest.raises(LedgerError, match="Pair reservation"):
        ledger.reserve("DU1", "pair", "20", "100", now)


def test_reservation_audit_preserves_unknown_and_excess_evidence(ledger):
    now = datetime.now(UTC)
    ledger.reserve("DU1", "r1", "20", "100", now)
    ledger.reserve("DU1", "r2", "20", "100", now)
    ledger.confirm_terminal("DU1", "r2", "cancelled", now)
    ledger.record_fill("DU1", "e1", "r1", "15", now)
    ledger.record_fill("DU1", "e2", "r1", "10", now)
    ledger.record_fill("DU1", "e3", None, "1", now)
    ledger.record_fill("DU1", "e4", "unknown", "1", now)
    reader = DailyExposureLedger(ledger.path, broker_mode="paper", read_only=True)
    result = reader.audit_reservations("DU1")
    assert result == dict(reservation_count=2, linked_reservation_count=1, unlinked_fill_count=1,
                          unknown_request_fill_count=1, over_reservation_count=1,
                          terminal_without_linked_fill_count=1, reconciled=False, authorizes_execution=False)
    assert reader.snapshot("DU1", now)["reserved_micros"] == 40_000_000


@pytest.mark.parametrize('overflow', ['reservation', 'fill'])
def test_reservation_audit_rejects_truncated_history(ledger, monkeypatch, overflow):
    from app.services.risk import daily_ledger

    now = datetime.now(UTC)
    ledger.reserve('DU1', 'r1', '10', '100', now)
    if overflow == 'reservation':
        ledger.reserve('DU1', 'r2', '10', '100', now)
    else:
        ledger.record_fill('DU1', 'e1', 'r1', '1', now)
        ledger.record_fill('DU1', 'e2', 'r1', '1', now)
    monkeypatch.setattr(daily_ledger, '_MAX_AUDIT_ROWS', 1)
    with pytest.raises(LedgerError, match=f'{overflow.capitalize()} history exceeds'):
        ledger.audit_reservations('DU1')


@pytest.mark.parametrize("request_id", [None, 123, "", " ", " padded", "padded ", "x" * 257])
def test_single_reservation_rejects_invalid_identity_without_writing(ledger, request_id):
    now = datetime.now(UTC)
    before = ledger.snapshot("DU1", now)
    with pytest.raises(LedgerError, match="request ID"):
        ledger.reserve("DU1", request_id, "10", "100", now)
    assert ledger.snapshot("DU1", now) == before


@pytest.mark.parametrize("request_id", [None, 123, "", " ", " r", "r ", "r" * 257])
def test_reservation_and_terminal_reject_invalid_request_identity(ledger, request_id):
    now = datetime.now(UTC)
    with pytest.raises(LedgerError, match="request ID"):
        ledger.reserve("DU1", request_id, "10", "100", now)
    with pytest.raises(LedgerError, match="request ID"):
        ledger.confirm_terminal("DU1", request_id, "cancelled", now)
    assert ledger.snapshot("DU1", now)["reserved_micros"] == 0
