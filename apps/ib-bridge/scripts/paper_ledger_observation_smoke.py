"""Read-only empty Paper observation through a disposable, non-authorizing ledger."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from pathlib import Path

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.risk.broker_intake import compare_stock_observations, ingest_stock_observations
from app.services.risk.daily_ledger import DailyExposureLedger
from app.services.trading import TradingService


def _validate_settings(settings: Settings, explicit_client_id: str | None) -> None:
    if (not explicit_client_id or not re.fullmatch(r'[1-9][0-9]{0,8}', explicit_client_id)
            or settings.ib_client_id != int(explicit_client_id)):
        raise TradingValidationError('An explicit nonzero IB_CLIENT_ID is required')
    if (settings.ib_target_mode != 'paper' or not settings.ib_read_only or settings.allow_paper_orders
            or settings.allow_live_orders or settings.enable_paper_margin_preview):
        raise TradingValidationError('Paper target, read-only mode and disabled submission/preview are required')


async def inspect_empty_paper(settings: Settings, *, explicit_client_id: str | None,
                              client_factory=IBGatewayClient, temporary_root: str | None = None) -> dict[str, object]:
    _validate_settings(settings, explicit_client_id)
    client = client_factory(settings)
    try:
        await client.connect()
        accounts = list(await client.managed_accounts())
        if (client.connected_mode != 'paper' or len(accounts) != 1 or not isinstance(accounts[0], str)
                or not accounts[0].startswith('DU') or
                (settings.ib_paper_account and settings.ib_paper_account != accounts[0])):
            raise TradingValidationError('A sole matching Paper account is required')
        generation = client._session_generation
        summary = await asyncio.wait_for(client.account_summary(), timeout=settings.ib_request_timeout_seconds)
        service = TradingService(settings)
        service._client = client
        await service._verify_risk_session(generation, accounts, 'Broker session changed during observation')
        if client.connected_mode != 'paper':
            raise TradingValidationError('Broker mode changed during observation')
        currency = service._account_base_currency(summary, accounts[0])
        if not currency:
            raise TradingValidationError('A base-currency candidate is unavailable or ambiguous')
        observed = await service.get_broker_execution_snapshot(requested_account=accounts[0])
        if observed.observed_count:
            return {'status': 'skipped_nonempty', 'history_complete': False, 'reconciled': False,
                    'authorizes_live_execution': False,
                    'notice': 'Nonempty observations require separately reviewed product validation; no data was recorded.'}
        with tempfile.TemporaryDirectory(prefix='etrader-paper-ledger-', dir=temporary_root) as directory:
            ledger = DailyExposureLedger(str(Path(directory) / 'ledger.sqlite'), broker_mode='paper')
            # UTC is a test-only calendar choice, not the broker trading-day policy.
            ledger.configure(accounts[0], currency, 'UTC')
            rows = ingest_stock_observations(ledger, observed, account=accounts[0])
            comparison = compare_stock_observations(ledger, observed, account=accounts[0])
            return {'status': 'empty_path_verified', 'rows': rows,
                    'observed_not_recorded_count': comparison['observed_not_recorded_count'],
                    'conflicting_count': comparison['conflicting_count'],
                    'history_complete': False, 'reconciled': False, 'authorizes_live_execution': False,
                    'notice': 'An empty observation does not prove complete history, currency freshness or readiness.'}
    finally:
        await client.disconnect()


def main() -> int:
    # Broker/library logs may include account details; never emit them from this smoke.
    logging.disable(logging.CRITICAL)
    try:
        settings = Settings()
        result = asyncio.run(inspect_empty_paper(settings, explicit_client_id=os.environ.get('IB_CLIENT_ID')))
    except Exception as exc:
        print(json.dumps({'status': 'unavailable', 'error_type': type(exc).__name__,
                          'notice': 'Check Paper settings and broker access without sharing credentials or account identifiers.'}))
        return 2
    print(json.dumps(result))
    return 0 if result['status'] == 'empty_path_verified' else 1


if __name__ == '__main__':
    raise SystemExit(main())
