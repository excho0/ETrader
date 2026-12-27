"""Read-only, non-authorizing Paper cash exposure diagnostic. Emits no balances."""
import asyncio
from datetime import UTC, datetime
import json
import logging
import os

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.services.ib_client import IBGatewayClient
from app.services.risk.cash_exposure import estimate_observed_cash_exposure
from app.services.risk.fx_quote_observation import observe_fx_quote
from app.services.trading import TradingService
from scripts.paper_ledger_observation_smoke import _validate_settings


async def inspect_cash(settings, *, explicit_client_id, client_factory=IBGatewayClient):
    _validate_settings(settings, explicit_client_id)
    client = client_factory(settings)
    try:
        await asyncio.wait_for(client.connect(), settings.ib_connect_timeout_seconds)
        accounts = list(await asyncio.wait_for(client.managed_accounts(), settings.ib_request_timeout_seconds))
        if (client.connected_mode != 'paper' or len(accounts) != 1 or not isinstance(accounts[0], str)
                or not accounts[0].startswith('DU') or
                (settings.ib_paper_account and settings.ib_paper_account != accounts[0])):
            raise TradingValidationError('A sole matching Paper account is required')
        account, generation = accounts[0], client._session_generation
        summary, _ = await client.observe_account_summary(account=account)
        base = TradingService._account_base_currency(summary, account)
        if not base:
            raise TradingValidationError('Base currency is unavailable')
        observation = await client.observe_account_multi(account=account, ledger_only=True)
        # Validate row identity and numeric values before requesting market data.
        currencies = set()
        nonzero_currencies = set()
        for row in observation.rows:
            if row.account != account or row.modelCode != '':
                raise TradingValidationError('Ambiguous account observation')
            if row.tag == 'CashBalance' and row.currency != 'BASE':
                currencies.add(row.currency)
                from decimal import Decimal, InvalidOperation
                try:
                    amount = Decimal(row.value)
                    if not amount.is_finite():
                        raise InvalidOperation
                except (InvalidOperation, TypeError, ValueError):
                    raise TradingValidationError('Invalid cash balance') from None
                if amount != 0:
                    nonzero_currencies.add(row.currency)
        if len(currencies) > 16:
            raise TradingValidationError('Cash currency limit exceeded')
        quotes = {}
        async with asyncio.timeout(settings.ib_request_timeout_seconds * 2):
            for currency in sorted(nonzero_currencies - {base}):
                quotes[currency] = await observe_fx_quote(client, account=account, from_currency=currency,
                                                          to_currency=base)
        if (not client.is_connected() or client.connected_mode != 'paper'
                or client._session_generation != generation or list(await client.managed_accounts()) != accounts):
            raise TradingValidationError('Paper session changed')
        result = estimate_observed_cash_exposure(observation, quotes, account=account, base_currency=base,
            generation=generation, max_age_seconds=settings.risk_account_observation_max_age_seconds, now=datetime.now(UTC))
        return {'status': 'observed', 'currency_count': result.currency_count, 'quote_count': len(quotes),
                'completeness_verified': False, 'broker_freshness_verified': False, 'authorizes_execution': False}
    finally:
        await client.disconnect()


def main():
    logging.disable(logging.CRITICAL)
    try:
        result = asyncio.run(inspect_cash(Settings(), explicit_client_id=os.environ.get('IB_CLIENT_ID')))
    except Exception as exc:
        print(json.dumps({'status': 'unavailable', 'error_type': type(exc).__name__, 'authorizes_execution': False}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
