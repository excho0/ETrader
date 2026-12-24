"""Compare selected Paper account callbacks with aggregate ledger callbacks.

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
from app.services.account_multi_observer import MAX_ROWS
from app.services.ib_client import IBGatewayClient
from app.services.risk.fx_observation_comparison import compare_account_value_rows
from scripts.paper_ledger_observation_smoke import _validate_settings


async def inspect_paper_aggregate_fx_comparison(settings: Settings, *, explicit_client_id: str | None,
                                                 full_account_values: bool = False,
                                                 client_factory=IBGatewayClient) -> dict[str, object]:
    _validate_settings(settings, explicit_client_id)
    if type(full_account_values) is not bool:
        raise TradingValidationError('An explicit account-update mode is required')
    client = client_factory(settings)
    ib = client.ib
    original_row = original_end = None
    listener = None
    summary_id = None
    future = None
    sent = False
    finished = False
    try:
        await client.connect()
        accounts = list(await client.managed_accounts())
        if (client.connected_mode != 'paper' or len(accounts) != 1 or not isinstance(accounts[0], str)
                or not accounts[0].startswith('DU') or accounts[0] != accounts[0].strip()
                or (settings.ib_paper_account and settings.ib_paper_account != accounts[0])):
            raise TradingValidationError('A sole matching Paper account is required')
        generation = client._session_generation
        selected = await client.observe_account_multi(account=accounts[0], ledger_only=not full_account_values)
        observer = client._account_multi_observer
        if (observer is None or not observer._hooks_intact() or observer.observer_session_id != selected.observer_session_id
                or client.ib is not ib or client._account_summary_observer is not None):
            raise TradingValidationError('Paper observation callbacks or broker identity changed')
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
            nonlocal finished
            if req_id != summary_id:
                original_end(req_id)
                return
            if not finished:
                finished = True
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
        if (not isinstance(summary_id, int) or isinstance(summary_id, bool) or summary_id <= 0
                or summary_id in observer.owned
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
                or client.ib is not ib or accounts_after != accounts or not observer._hooks_intact()
                or observer.observer_session_id != selected.observer_session_id or selected.account != accounts[0]
                or selected.session_generation != generation or failed or invalid
                or ib.wrapper.accountSummary is not capture or ib.wrapper.accountSummaryEnd is not capture_end):
            raise TradingValidationError('Paper account or session changed during ledger comparison')
        stamp = selected.observed_at
        if not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None:
            raise TradingValidationError('Selected account observation time is invalid')
        age = (datetime.now(UTC) - stamp.astimezone(UTC)).total_seconds()
        if (not math.isfinite(age) or age < 0 or age > settings.risk_account_observation_max_age_seconds or age > 10.0):
            raise TradingValidationError('Selected account observation is stale or too far from the aggregate')
        raw_counts = compare_account_value_rows(selected.rows, accounts[0], tuple(rows), 'All')
        counts = {tag: {'matched': item['matched'], 'different': item['different'],
                        'selected_only': item['ledger_only'], 'aggregate_only': item['full_only'],
                        'ambiguous': item['ambiguous']} for tag, item in raw_counts.items()}
        return {'status': 'observed', 'full_account_values': full_account_values, 'counts_by_tag': counts,
                'selected_account_ready_key_seen': selected.account_ready_key_seen,
                'selected_end_marker_seen': selected.end_marker_seen,
                'aggregate_attributed_to_selected': False, 'coverage_verified': False,
                'value_freshness_verified': False, 'independently_corroborated': False,
                'authorizes_execution': False,
                'notice': 'Aggregate rows are not attributed to the selected account; agreement proves neither coverage nor readiness.'}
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
    parser.add_argument('--full-account-values', action='store_true')
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(inspect_paper_aggregate_fx_comparison(Settings(),
            explicit_client_id=os.environ.get('IB_CLIENT_ID'), full_account_values=args.full_account_values))
    except Exception as exc:
        print(json.dumps({'status': 'unavailable', 'error_type': type(exc).__name__,
                          'notice': 'Check Paper connection and account access without sharing credentials.'}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
