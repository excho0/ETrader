"""Run a disposable, read-only Paper FX comparison; never prints account data."""
import argparse
import asyncio
import json
import logging

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.risk.fx_observation_comparison import compare_fx_observations


async def compare_paper(settings: Settings):
    if (settings.ib_target_mode != 'paper' or not settings.ib_read_only
            or settings.allow_paper_orders or settings.allow_live_orders or settings.ib_client_id <= 0):
        raise TradingValidationError('An isolated read-only Paper session is required')
    client = IBGatewayClient(settings)
    try:
        await client.ensure_connected()
        accounts = await asyncio.wait_for(client.managed_accounts(), settings.ib_request_timeout_seconds)
        if len(accounts) != 1 or client.connected_mode != 'paper':
            raise TradingValidationError('A sole Paper account is required')
        generation = client._session_generation
        ledger = await client.observe_account_multi(account=accounts[0], ledger_only=True)
        full = await client.observe_account_multi(account=accounts[0], ledger_only=False)
        after = await asyncio.wait_for(client.managed_accounts(), settings.ib_request_timeout_seconds)
        if (after != accounts or not client.is_connected() or client.connected_mode != 'paper'
                or client._session_generation != generation or client._account_multi_observer is None
                or not client._account_multi_observer._hooks_intact()):
            raise TradingValidationError('Paper account or session changed during comparison')
        result = compare_fx_observations(ledger, full, account=accounts[0], session_generation=generation,
                                         max_age_seconds=30, max_separation_seconds=10)
        return {'counts_by_tag': result.counts, 'ledger_account_ready_key_seen': result.ledger_account_ready_key_seen,
                'full_account_ready_key_seen': result.full_account_ready_key_seen,
                'ledger_end_marker_seen': result.ledger_end_marker_seen,
                'full_end_marker_seen': result.full_end_marker_seen, 'authorizes_execution': False,
                'notice': 'Same-broker sequential observations do not prove freshness, completeness or readiness.'}
    finally:
        await client.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', required=True)
    parser.add_argument('--port', required=True, type=int)
    parser.add_argument('--client-id', required=True, type=int, help='Unique disposable Paper client ID')
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        settings = Settings(env='test', ib_target_mode='paper', ib_gateway_host=args.host,
                            ib_gateway_paper_port=args.port, ib_tws_host=args.host, ib_tws_paper_port=args.port,
                            ib_client_id=args.client_id, ib_read_only=True, allow_paper_orders=False,
                            allow_live_orders=False, ib_request_timeout_seconds=10)
        result = asyncio.run(compare_paper(settings))
    except Exception as exc:
        print(json.dumps({'status': 'unavailable', 'error_type': type(exc).__name__}))
        return 2
    print(json.dumps({'status': 'observed', **result}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
