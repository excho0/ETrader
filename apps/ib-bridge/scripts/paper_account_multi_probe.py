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
from ib_async._requests import ReqIdKey
from app.services.ib_client import IBGatewayClient
from app.services.risk.fx_observation_comparison import compare_fx_observations
from scripts.paper_ledger_observation_smoke import _validate_settings

MAX_ROWS = 2048
TAGS = (
    'CashBalance', 'TotalCashBalance', 'TotalCashValue', 'SettledCash', 'ExchangeRate',
    '$LEDGER-CashBalance', '$LEDGER-TotalCashBalance', '$LEDGER-ExchangeRate',
    '$LEDGER-TotalCashValue', '$LEDGER-SettledCash',
)


async def inspect_paper_account_multi(settings: Settings, *, explicit_client_id: str | None,
                                      ledger_only: bool, client_factory=IBGatewayClient) -> dict[str, object]:
    _validate_settings(settings, explicit_client_id)
    if type(ledger_only) is not bool:
        raise TradingValidationError('An explicit account-update mode is required')
    client = client_factory(settings)
    ib = client.ib
    request_id = None
    original_callback = None
    original_end = None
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
        original_end = ib.wrapper.accountUpdateMultiEnd
        categories = {'selected': 0, 'aggregate': 0, 'other': 0}
        tag_counts = {tag: 0 for tag in TAGS}
        model_rows = {'empty': 0, 'nonempty': 0}
        rows = 0
        overflow = False
        request_failed = False
        finished = False
        not_ready = False
        account_ready_key_seen = False
        end_marker_seen = False

        def capture(callback_id, account, model, tag, value, currency):
            nonlocal rows, overflow, not_ready, account_ready_key_seen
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
                    account_ready_key_seen = True
                    if str(value).strip().lower() in ('false', '0'):
                        not_ready = True

        def on_error(callback_id, _code, _message, _contract):
            nonlocal request_failed
            if callback_id == request_id:
                request_failed = True

        def capture_end(callback_id):
            nonlocal end_marker_seen
            if callback_id == request_id:
                end_marker_seen = True
            original_end(callback_id)

        listener = on_error
        ib.wrapper.accountUpdateMulti = capture
        ib.wrapper.accountUpdateMultiEnd = capture_end
        ib.errorEvent.connect(listener)
        request_id = ib.client.getReqId()
        if not isinstance(request_id, int) or isinstance(request_id, bool) or request_id <= 0:
            raise TradingValidationError('Invalid account observation request identity')
        request_key = ReqIdKey(request_id)
        if ib.wrapper.requests.answering(request_key):
            raise TradingValidationError('Account observation request ID is already active')
        future = ib.wrapper.requests.open(request_key).future
        sent = True
        ib.client.reqAccountUpdatesMulti(request_id, accounts[0], '', ledger_only)
        await asyncio.wait_for(future, timeout=settings.ib_request_timeout_seconds)
        finished = True
        if request_failed or overflow or not end_marker_seen:
            raise TradingValidationError('Account observation failed or exceeded the row limit')
        if (not client.is_connected() or client._session_generation != generation or client.connected_mode != 'paper'
                or list(await client.managed_accounts()) != accounts or not client.is_connected()
                or client._session_generation != generation or client.connected_mode != 'paper'):
            raise TradingValidationError('Paper session changed during account observation')
        return {'status': 'observed', 'ledger_only': ledger_only, 'row_count': rows,
                'account_scope_counts': categories, 'selected_model_counts': model_rows,
                'selected_per_currency_tag_counts': tag_counts, 'account_ready_key_seen': account_ready_key_seen,
                'end_marker_seen': end_marker_seen,
                'not_ready_reported': not_ready,
                'coverage_verified': False, 'value_freshness_verified': False, 'authorizes_execution': False,
                'notice': 'Callback counts do not prove completeness, valuation freshness, or trading readiness.'}
    finally:
        try:
            if sent and request_id is not None and client.is_connected():
                ib.client.cancelAccountUpdatesMulti(request_id)
            if request_id is not None:
                ib.wrapper.requests.withdraw(ReqIdKey(request_id))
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
                    if original_end is not None:
                        ib.wrapper.accountUpdateMultiEnd = original_end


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
                'account_ready_key_seen': observation.account_ready_key_seen,
                'end_marker_seen': observation.end_marker_seen,
                'coverage_verified': observation.completeness_verified,
                'value_freshness_verified': observation.broker_value_freshness_verified,
                'authorizes_execution': observation.authorizes_execution,
                'notice': 'Callback counts do not prove completeness, valuation freshness, or trading readiness.'}
    finally:
        await client.disconnect()


async def compare_paper_account_multi_modes(settings: Settings, *, explicit_client_id: str | None,
                                            client_factory=IBGatewayClient) -> dict[str, object]:
    """Compare two sequential observations in one disposable read-only session."""
    _validate_settings(settings, explicit_client_id)
    client = client_factory(settings)
    try:
        await client.connect()
        accounts = list(await client.managed_accounts())
        if (client.connected_mode != 'paper' or len(accounts) != 1 or not isinstance(accounts[0], str)
                or not accounts[0].startswith('DU') or accounts[0] != accounts[0].strip()
                or (settings.ib_paper_account and settings.ib_paper_account != accounts[0])):
            raise TradingValidationError('A sole matching Paper account is required')
        generation = client._session_generation
        ledger = await client.observe_account_multi(account=accounts[0], ledger_only=True)
        full = await client.observe_account_multi(account=accounts[0], ledger_only=False)
        accounts_after = list(await asyncio.wait_for(client.managed_accounts(), timeout=settings.ib_request_timeout_seconds))
        if (not client.is_connected() or client.connected_mode != 'paper' or client._session_generation != generation
                or accounts_after != accounts or not client.is_connected() or client.connected_mode != 'paper'
                or client._session_generation != generation or client._account_multi_observer is None
                or client._account_multi_observer.observer_session_id != ledger.observer_session_id
                or not client._account_multi_observer._hooks_intact()):
            raise TradingValidationError('Paper session changed during account comparison')
        result = compare_fx_observations(ledger, full, account=accounts[0], session_generation=generation,
                                         max_age_seconds=settings.risk_account_observation_max_age_seconds,
                                         max_separation_seconds=10.0)
        return {'status': 'observed', 'counts_by_tag': result.counts,
                'ledger_account_ready_key_seen': result.ledger_account_ready_key_seen,
                'full_account_ready_key_seen': result.full_account_ready_key_seen,
                'ledger_end_marker_seen': result.ledger_end_marker_seen,
                'full_end_marker_seen': result.full_end_marker_seen,
                'coverage_verified': result.completeness_verified,
                'value_freshness_verified': result.broker_value_freshness_verified,
                'independently_corroborated': result.independently_corroborated,
                'authorizes_execution': result.authorizes_execution,
                'notice': 'Sequential observations share a broker; counts prove neither completeness nor readiness.'}
    finally:
        await client.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description='Redacted read-only Paper account update probe')
    parser.add_argument('--all-account-values', action='store_true', help='request broader account values')
    parser.add_argument('--isolated-observer', action='store_true', help='exercise the isolated request observer')
    parser.add_argument('--compare-modes', action='store_true', help='compare two non-authorizing observations')
    args = parser.parse_args()
    if args.compare_modes and (args.all_account_values or args.isolated_observer):
        parser.error('--compare-modes cannot be combined with other observation modes')
    logging.disable(logging.CRITICAL)
    try:
        if args.compare_modes:
            result = asyncio.run(compare_paper_account_multi_modes(Settings(),
                               explicit_client_id=os.environ.get('IB_CLIENT_ID')))
        else:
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
