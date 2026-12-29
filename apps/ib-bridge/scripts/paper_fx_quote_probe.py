"""Read-only Paper FX quote probe; output excludes account and market values."""
import argparse
import asyncio
import json
import logging
import os

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.risk.fx_quote_observation import FxQuoteSideUnavailable, observe_fx_quote
from scripts.paper_ledger_observation_smoke import _validate_settings


_SAFE_ERROR_CATEGORIES = {
    'A sole matching Paper account is required': 'paper_account_binding_failed',
    'FX quote requires explicit uppercase three-letter currencies': 'invalid_currency',
    'FX quote pair and direction are invalid': 'invalid_pair',
    'FX quote requires the selected Paper account': 'paper_account_binding_failed',
    'FX quote connection timed out': 'connection_timeout',
    'FX quote requires a valid broker session generation': 'session_unavailable',
    'Paper session changed during FX quote observation': 'session_changed',
    'FX quote account observation timed out': 'account_observation_timeout',
    'Paper account or session changed during FX quote observation': 'session_changed',
    'FX contract qualification timed out': 'contract_qualification_timeout',
    'FX quote requires exactly one qualified contract': 'contract_unavailable',
    'FX quote contract identity is ambiguous or mismatched': 'contract_identity_mismatch',
    'FX quote observation timed out': 'market_data_timeout',
    'FX quote market data request was rejected': 'market_data_request_rejected',
    'A live FX quote feed was not received': 'live_feed_unavailable',
    'FX quote market data contract does not match the qualified contract': 'ticker_contract_mismatch',
    'FX quote side or receipt timestamp is invalid': 'invalid_quote_side',
    'FX quote side is stale or in the future': 'stale_or_future_quote',
    'FX quote is crossed': 'crossed_market',
    'FX conversion estimate is invalid': 'invalid_conversion',
}


def safe_error_category(error: TradingValidationError) -> str:
    """Map known validation failures to fixed labels without exposing details."""
    return _SAFE_ERROR_CATEGORIES.get(error.message, 'paper_fx_observation_rejected')


async def inspect_paper_fx_quote(settings: Settings, *, explicit_client_id: str | None,
                                 from_currency: str, to_currency: str, inverse: bool = False,
                                 client_factory=IBGatewayClient) -> dict[str, object]:
    _validate_settings(settings, explicit_client_id)
    client = client_factory(settings)
    try:
        await client.connect()
        accounts = list(await client.managed_accounts())
        if (client.connected_mode != 'paper' or len(accounts) != 1 or not isinstance(accounts[0], str)
                or not accounts[0].startswith('DU')
                or (settings.ib_paper_account and settings.ib_paper_account != accounts[0])):
            raise TradingValidationError('A sole matching Paper account is required')
        observed = await observe_fx_quote(client, account=accounts[0], from_currency=from_currency,
                                          to_currency=to_currency, inverse=inverse)
        return {'status': 'observed', 'inverse': observed.inverse, 'both_sides_received': True,
                'authorizes_execution': False, 'account_balance_coverage_verified': False,
                'notice': 'A quote observation is not proof of account coverage, execution prices, or trading readiness.'}
    finally:
        await client.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description='Non-authorizing Paper FX quote observation')
    parser.add_argument('--from-currency', required=True)
    parser.add_argument('--to-currency', required=True)
    parser.add_argument('--inverse', action='store_true')
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(inspect_paper_fx_quote(Settings(), explicit_client_id=os.environ.get('IB_CLIENT_ID'),
            from_currency=args.from_currency, to_currency=args.to_currency, inverse=args.inverse))
    except FxQuoteSideUnavailable as exc:
        print(json.dumps({'status': 'unavailable', 'side': exc.side, 'error_category': exc.category, 'sides': getattr(exc, 'sides', {}),
                          'authorizes_execution': False}))
        return 2
    except TradingValidationError as exc:
        print(json.dumps({'status': 'unavailable', 'error_category': safe_error_category(exc),
                          'notice': 'Check Paper connection and market-data access without sharing credentials.'}))
        return 2
    except Exception as exc:
        print(json.dumps({'status': 'unavailable', 'error_type': type(exc).__name__,
                          'notice': 'Check Paper connection and market-data access without sharing credentials.'}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
