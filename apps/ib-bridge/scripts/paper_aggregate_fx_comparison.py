"""Compare account-scoped Paper values with aggregate ledger callbacks.

This disposable diagnostic emits counts only. Aggregate rows are not assigned
an account, and this comparison can never establish trading readiness.
"""
import argparse
import asyncio
from datetime import UTC, datetime
import json
import logging
import math
import os

from ib_async import AccountValue

from app.core.config import Settings
from app.core.errors import TradingValidationError
from ib_async._requests import ReqIdKey
from app.services.isolated_account_values import MAX_ROWS
from app.services.ib_client import IBGatewayClient
from app.services.risk.fx_observation_comparison import compare_account_value_rows
from scripts.paper_ledger_observation_smoke import _validate_settings


async def inspect_paper_aggregate_fx_comparison(settings: Settings, *, explicit_client_id: str | None,
                                                 client_factory=IBGatewayClient) -> dict[str, object]:
    _validate_settings(settings, explicit_client_id)
    client = client_factory(settings)
    ib = client.ib
    original_row = original_end = None
    listener = None
    summary_id = None
    future = None
    sent = False
    finished = False
    aggregate_at = None
    try:
        await client.connect()
        accounts = list(await client.managed_accounts())
        if (client.connected_mode != 'paper' or len(accounts) != 1 or not isinstance(accounts[0], str)
                or not accounts[0].startswith('DU') or accounts[0] != accounts[0].strip()
                or (settings.ib_paper_account and settings.ib_paper_account != accounts[0])):
            raise TradingValidationError('A sole matching Paper account is required')
        generation = client._session_generation
        selected_account = accounts[0]
        selected_generation = client._session_generation
        selected_rows, selected_at = await client.observe_account_summary(account=selected_account)
        if (client.ib is not ib or not client.is_connected() or client.connected_mode != 'paper'
                or client._session_generation != selected_generation
                or await client.managed_accounts() != accounts):
            raise TradingValidationError('Paper account or session changed during selected-account observation')
        if (not isinstance(selected_rows, list) or not selected_rows or len(selected_rows) > MAX_ROWS
                or not isinstance(selected_at, datetime) or selected_at.tzinfo is None
                or selected_at.utcoffset() is None
                or any(getattr(row, 'account', None) != selected_account for row in selected_rows)):
            raise TradingValidationError('Selected-account observation is incomplete or ambiguous')
        rows = []
        invalid = False
        failed = False
        original_row = ib.wrapper.accountSummary
        original_end = ib.wrapper.accountSummaryEnd

        def capture(req_id, account, tag, value, currency):
            nonlocal invalid
            if req_id != summary_id:
                original_row(req_id, account, tag, value, currency)
                return
            if finished:
                return
            if (account != 'All' or not all(isinstance(item, str) for item in (tag, value, currency))
                    or not tag or len(rows) >= MAX_ROWS):
                invalid = True
                return
            rows.append(AccountValue(account, tag, value, currency, ''))

        def capture_end(req_id):
            nonlocal finished, aggregate_at
            if req_id != summary_id:
                original_end(req_id)
                return
            if not finished:
                finished = True
                aggregate_at = datetime.now(UTC)
                original_end(req_id)

        def on_error(req_id, _code, _message, _contract):
            nonlocal failed
            if req_id == summary_id:
                failed = True

        listener = on_error
        ib.wrapper.accountSummary = capture
        ib.wrapper.accountSummaryEnd = capture_end
        ib.errorEvent.connect(listener)
        summary_id = ib.client.getReqId()
        if (not isinstance(summary_id, int) or isinstance(summary_id, bool)
                or not 0 <= summary_id < 2_147_483_647
                or ib.wrapper.requests.answering(ReqIdKey(summary_id))):
            raise TradingValidationError('Aggregate ledger request identity is invalid or reused')
        request_key = ReqIdKey(summary_id)
        future = ib.wrapper.requests.open(request_key).future
        sent = True
        ib.client.reqAccountSummary(summary_id, 'All', '$LEDGER:ALL')
        await asyncio.wait_for(future, timeout=settings.ib_request_timeout_seconds)
        if failed or invalid or ib.wrapper.accountSummary is not capture or ib.wrapper.accountSummaryEnd is not capture_end:
            raise TradingValidationError('Aggregate ledger observation failed or was ambiguous')
        accounts_after = list(await asyncio.wait_for(client.managed_accounts(), timeout=settings.ib_request_timeout_seconds))
        if (not client.is_connected() or client.connected_mode != 'paper' or client._session_generation != generation
                or client.ib is not ib or accounts_after != accounts or failed or invalid or not finished
                or aggregate_at is None or not rows or client._session_generation != selected_generation
                or ib.wrapper.accountSummary is not capture or ib.wrapper.accountSummaryEnd is not capture_end):
            raise TradingValidationError('Paper account or session changed during ledger comparison')
        now = datetime.now(UTC)
        age = (now - selected_at.astimezone(UTC)).total_seconds()
        separation = (aggregate_at.astimezone(UTC) - selected_at.astimezone(UTC)).total_seconds()
        if (not math.isfinite(age) or age < 0 or age > settings.risk_account_observation_max_age_seconds
                or not math.isfinite(separation) or separation < 0 or separation > 10.0):
            raise TradingValidationError('Selected account observation is stale or too far from the aggregate')
        raw_counts = compare_account_value_rows(tuple(selected_rows), selected_account, tuple(rows), 'All')
        counts = {tag: {'matched': item['matched'], 'different': item['different'],
                        'selected_only': item['ledger_only'], 'aggregate_only': item['full_only'],
                        'ambiguous': item['ambiguous']} for tag, item in raw_counts.items()}
        return {'status': 'observed', 'counts_by_tag': counts,
                'selected_account_row_count': len(selected_rows), 'aggregate_row_count': len(rows),
                'time_separation_seconds': round(separation, 3),
                'selected_account_end_marker_seen': True,
                'aggregate_end_marker_seen': finished,
                'aggregate_attributed_to_selected': False, 'coverage_verified': False,
                'value_freshness_verified': False, 'independently_corroborated': False,
                'authorizes_execution': False,
                'notice': 'The sequential account and aggregate callbacks are not an atomic snapshot; aggregate rows are not attributed to the selected account. Agreement proves neither coverage nor readiness.'}
    finally:
        try:
            if summary_id is not None:
                ib.wrapper.requests.withdraw(ReqIdKey(summary_id))
            if sent and summary_id is not None and client.is_connected():
                ib.client.cancelAccountSummary(summary_id)
        finally:
            try:
                if listener is not None:
                    ib.errorEvent.disconnect(listener)
            finally:
                try:
                    await client.disconnect()
                finally:
                    if original_row is not None:
                        ib.wrapper.accountSummary = original_row
                    if original_end is not None:
                        ib.wrapper.accountSummaryEnd = original_end


def main() -> int:
    parser = argparse.ArgumentParser(description='Redacted Paper account vs aggregate FX comparison')
    parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(inspect_paper_aggregate_fx_comparison(Settings(),
            explicit_client_id=os.environ.get('IB_CLIENT_ID')))
    except Exception as exc:
        print(json.dumps({'status': 'unavailable', 'error_type': type(exc).__name__,
                          'notice': 'Check Paper connection and account access without sharing credentials.'}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
