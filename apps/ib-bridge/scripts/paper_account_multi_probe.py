"""Read-only, redacted IBKR account-update-multi callback metadata probe.

A completed callback stream is neither proof of completeness nor a trading gate.
Account IDs, currencies and values are never returned or logged.
"""
import argparse
import asyncio
import json
import logging
import os

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient
from scripts.paper_ledger_observation_smoke import _validate_settings

MAX_ROWS = 2048
TAGS = ('CashBalance', 'TotalCashBalance', 'TotalCashValue', 'SettledCash', 'ExchangeRate')


async def inspect_paper_account_multi(settings: Settings, *, explicit_client_id: str | None,
                                      ledger_only: bool, client_factory=IBGatewayClient) -> dict[str, object]:
    _validate_settings(settings, explicit_client_id)
    if type(ledger_only) is not bool:
        raise TradingValidationError('An explicit account-update mode is required')
    client = client_factory(settings)
    ib = client.ib
    request_id = None
    original_callback = None
    listener = None
    sent = False
    try:
        await client.connect()
        accounts = list(await client.managed_accounts())
        if (client.connected_mode != 'paper' or len(accounts) != 1 or not isinstance(accounts[0], str)
                or not accounts[0].startswith('DU') or accounts[0] != accounts[0].strip()
                or (settings.ib_paper_account and settings.ib_paper_account != accounts[0])):
            raise TradingValidationError('A sole matching Paper account is required')
        generation = client._session_generation
        original_callback = ib.wrapper.accountUpdateMulti
        categories = {'selected': 0, 'aggregate': 0, 'other': 0}
        tag_counts = {tag: 0 for tag in TAGS}
        model_rows = {'empty': 0, 'nonempty': 0}
        rows = 0
        overflow = False
        request_failed = False
        finished = False
        not_ready = False
        ready_marker_seen = False

        def capture(callback_id, account, model, tag, value, currency):
            nonlocal rows, overflow, not_ready, ready_marker_seen
            if callback_id != request_id:
                original_callback(callback_id, account, model, tag, value, currency)
                return
            if finished:
                return
            rows += 1
            if rows > MAX_ROWS:
                overflow = True
                return
            category = 'selected' if account == accounts[0] else 'aggregate' if account == 'All' else 'other'
            categories[category] += 1
            if category == 'selected':
                model_rows['empty' if model == '' else 'nonempty'] += 1
                if tag in tag_counts and currency not in ('', 'BASE'):
                    tag_counts[tag] += 1
                if tag == 'accountReady':
                    ready_marker_seen = True
                    if str(value).strip().lower() in ('false', '0'):
                        not_ready = True

        def on_error(callback_id, _code, _message, _contract):
            nonlocal request_failed
            if callback_id == request_id:
                request_failed = True

        listener = on_error
        ib.wrapper.accountUpdateMulti = capture
        ib.errorEvent.connect(listener)
        request_id = ib.client.getReqId()
        if not isinstance(request_id, int) or isinstance(request_id, bool) or request_id <= 0:
            raise TradingValidationError('Invalid account observation request identity')
        future = ib.wrapper.startReq(request_id)
        sent = True
        ib.client.reqAccountUpdatesMulti(request_id, accounts[0], '', ledger_only)
        await asyncio.wait_for(future, timeout=settings.ib_request_timeout_seconds)
        finished = True
        if request_failed or overflow:
            raise TradingValidationError('Account observation failed or exceeded the row limit')
        if (not client.is_connected() or client._session_generation != generation or client.connected_mode != 'paper'
                or list(await client.managed_accounts()) != accounts or not client.is_connected()
                or client._session_generation != generation or client.connected_mode != 'paper'):
            raise TradingValidationError('Paper session changed during account observation')
        return {'status': 'observed', 'ledger_only': ledger_only, 'row_count': rows,
                'account_scope_counts': categories, 'selected_model_counts': model_rows,
                'selected_per_currency_tag_counts': tag_counts, 'ready_marker_seen': ready_marker_seen,
                'not_ready_reported': not_ready,
                'coverage_verified': False, 'value_freshness_verified': False, 'authorizes_execution': False,
                'notice': 'Callback counts do not prove completeness, valuation freshness, or trading readiness.'}
    finally:
        try:
            if sent and request_id is not None and client.is_connected():
                ib.client.cancelAccountUpdatesMulti(request_id)
        finally:
            try:
                if listener is not None:
                    ib.errorEvent.disconnect(listener)
            finally:
                try:
                    await client.disconnect()
                finally:
                    if original_callback is not None:
                        ib.wrapper.accountUpdateMulti = original_callback


async def inspect_paper_account_multi_observer(settings: Settings, *, explicit_client_id: str | None,
                                               ledger_only: bool, client_factory=IBGatewayClient) -> dict[str, object]:
    """Exercise the isolated observer while emitting only aggregate metadata."""
    _validate_settings(settings, explicit_client_id)
    if type(ledger_only) is not bool:
        raise TradingValidationError('An explicit account-update mode is required')
    client = client_factory(settings)
    try:
        await client.connect()
        accounts = list(await client.managed_accounts())
        if (client.connected_mode != 'paper' or len(accounts) != 1 or not isinstance(accounts[0], str)
                or not accounts[0].startswith('DU') or accounts[0] != accounts[0].strip()
                or (settings.ib_paper_account and settings.ib_paper_account != accounts[0])):
            raise TradingValidationError('A sole matching Paper account is required')
        observation = await client.observe_account_multi(account=accounts[0], ledger_only=ledger_only)
        counts = {tag: 0 for tag in TAGS}
        for row in observation.rows:
            if row.tag in counts and row.currency not in ('', 'BASE'):
                counts[row.tag] += 1
        return {'status': 'observed', 'source': 'isolated_observer', 'ledger_only': ledger_only,
                'row_count': len(observation.rows), 'selected_per_currency_tag_counts': counts,
                'ready_marker_seen': observation.ready_marker_seen,
                'coverage_verified': observation.completeness_verified,
                'value_freshness_verified': observation.broker_value_freshness_verified,
                'authorizes_execution': observation.authorizes_execution,
                'notice': 'Callback counts do not prove completeness, valuation freshness, or trading readiness.'}
    finally:
        await client.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description='Redacted read-only Paper account update probe')
    parser.add_argument('--all-account-values', action='store_true', help='request broader account values')
    parser.add_argument('--isolated-observer', action='store_true', help='exercise the isolated request observer')
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        probe = inspect_paper_account_multi_observer if args.isolated_observer else inspect_paper_account_multi
        result = asyncio.run(probe(Settings(), explicit_client_id=os.environ.get('IB_CLIENT_ID'),
                                   ledger_only=not args.all_account_values))
    except Exception as exc:
        print(json.dumps({'status': 'unavailable', 'error_type': type(exc).__name__,
                          'notice': 'Check Paper connection and account access without sharing credentials.'}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
