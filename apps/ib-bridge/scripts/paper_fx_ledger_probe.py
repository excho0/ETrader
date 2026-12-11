"""Redacted FX ledger diagnostics using a disposable read-only Paper session.

This relies on ib_async's pinned callbacks. It does not expose broker values,
infer account ownership of aggregate rows, or authorize orders.
"""
import asyncio
import json
import logging
import os

from app.core.config import Settings
from app.core.errors import TradingValidationError
from ib_async._requests import ReqIdKey
from app.services.ib_client import IBGatewayClient
from scripts.paper_ledger_observation_smoke import _validate_settings

MAX_ROWS = 2048
TAGS = ('CashBalance', 'TotalCashBalance', 'TotalCashValue', 'SettledCash', 'ExchangeRate')


async def inspect_paper_fx_ledger(settings: Settings, *, explicit_client_id: str | None,
                                  client_factory=IBGatewayClient) -> dict[str, object]:
    _validate_settings(settings, explicit_client_id)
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
                or not accounts[0].startswith('DU') or
                (settings.ib_paper_account and settings.ib_paper_account != accounts[0])):
            raise TradingValidationError('A sole matching Paper account is required')
        generation = client._session_generation
        original_callback = ib.wrapper.accountSummary
        counts = {'selected': 0, 'aggregate': 0, 'other': 0}
        tag_counts = {tag: 0 for tag in TAGS}
        rows = 0
        overflow = False
        request_failed = False

        def capture(callback_id, account, tag, _value, currency):
            nonlocal rows, overflow
            if callback_id != request_id:
                original_callback(callback_id, account, tag, _value, currency)
                return
            rows += 1
            if rows > MAX_ROWS:
                overflow = True
                return
            category = 'selected' if account == accounts[0] else 'aggregate' if account == 'All' else 'other'
            counts[category] += 1
            if tag in tag_counts and currency not in ('', 'BASE'):
                tag_counts[tag] += 1

        def on_error(callback_id, _code, _message, _contract):
            nonlocal request_failed
            if callback_id == request_id:
                request_failed = True

        listener = on_error
        ib.wrapper.accountSummary = capture
        ib.errorEvent.connect(listener)
        request_id = ib.client.getReqId()
        request_key = ReqIdKey(request_id)
        if ib.wrapper.requests.answering(request_key):
            raise TradingValidationError('Ledger request ID is already active')
        future = ib.wrapper.requests.open(request_key).future
        sent = True
        ib.client.reqAccountSummary(request_id, 'All', '$LEDGER:ALL')
        await asyncio.wait_for(future, timeout=settings.ib_request_timeout_seconds)
        if request_failed or overflow:
            raise TradingValidationError('Ledger request failed or exceeded the observation limit')
        if (not client.is_connected() or client._session_generation != generation or client.connected_mode != 'paper'
                or list(await client.managed_accounts()) != accounts or not client.is_connected()
                or client._session_generation != generation or client.connected_mode != 'paper'):
            raise TradingValidationError('Paper session changed during ledger observation')
        return {'status': 'observed', 'account_scope_counts': counts,
                'per_currency_tag_counts': tag_counts, 'row_count': rows,
                'account_attribution_verified': False, 'coverage_verified': False,
                'authorizes_execution': False,
                'notice': 'Counts are callback metadata only; aggregate rows are not attributed to the selected account.'}
    finally:
        # Disconnect before restoring the callback: no late row can contaminate
        # another session's shared account-summary cache.
        try:
            if sent and request_id is not None and client.is_connected():
                ib.client.cancelAccountSummary(request_id)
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
                        ib.wrapper.accountSummary = original_callback


def main() -> int:
    logging.disable(logging.CRITICAL)
    try:
        settings = Settings()
        result = asyncio.run(inspect_paper_fx_ledger(settings, explicit_client_id=os.environ.get('IB_CLIENT_ID')))
    except Exception as exc:
        print(json.dumps({'status': 'unavailable', 'error_type': type(exc).__name__,
                          'notice': 'Check Paper settings without sharing credentials or account identifiers.'}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
