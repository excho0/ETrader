"""Read-only FX quote evidence; it never authorizes an order or values cash balances.

A live tick is still only a market observation, not a bound on a future fill.
This primitive is deliberately not connected to the execution risk gate.
"""
import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
import math

from ib_async import Forex

from app.core.errors import TradingValidationError


@dataclass(frozen=True)
class FxQuoteObservation:
    account: str = field(repr=False)
    session_generation: int
    from_currency: str
    to_currency: str
    con_id: int
    contract_base: str
    contract_quote: str
    exchange: str
    bid: float
    ask: float
    bid_received_at: datetime
    ask_received_at: datetime
    estimated_conversion_rate: float
    inverse: bool
    authorizes_execution: bool = False


def _currency(value: object) -> str:
    if not isinstance(value, str) or len(value) != 3 or not value.isascii() or not value.isalpha() or value != value.upper():
        raise TradingValidationError('FX quote requires explicit uppercase three-letter currencies')
    return value


def _validate_contract(contract, expected_base: str, expected_quote: str) -> int:
    con_id = getattr(contract, 'conId', None)
    if (not isinstance(con_id, int) or isinstance(con_id, bool) or con_id <= 0
            or getattr(contract, 'secType', None) != 'CASH'
            or getattr(contract, 'symbol', None) != expected_base
            or getattr(contract, 'currency', None) != expected_quote
            or getattr(contract, 'exchange', None) != 'IDEALPRO'):
        raise TradingValidationError('FX quote contract identity is ambiguous or mismatched')
    return con_id


class FxQuoteSideUnavailable(TradingValidationError):
    """Sanitized side-specific evidence without price or account data."""

    def __init__(self, side: str, category: str):
        self.side = side
        self.category = category
        super().__init__(f"FX quote {side} unavailable: {category}")


def quote_side_diagnostics(client, ticker, max_age_seconds: float) -> dict[str, str]:
    """Classify both sides without exposing values or granting execution authority."""
    result = {}
    for side in ("bid", "ask"):
        try:
            _side(client, ticker, side, max_age_seconds)
            result[side] = "valid"
        except FxQuoteSideUnavailable as exc:
            result[side] = exc.category
    return result


def _side(client, ticker, side: str, max_age_seconds: float) -> tuple[float, datetime]:
    value = getattr(ticker, side, None)
    receipt = getattr(client, 'ticker_side_receipt', None)
    if callable(receipt):
        stamp, observed = receipt(ticker, side)
    else:
        observed = getattr(ticker, f'_etrader_{side}_received_price', None)
        stamp = getattr(ticker, f'_etrader_{side}_received_at', None)
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not isinstance(observed, (int, float)) or isinstance(observed, bool)
            or not math.isfinite(value) or value <= 0 or value != observed
            or not isinstance(stamp, datetime) or stamp.tzinfo is None or stamp.utcoffset() is None):
        raise FxQuoteSideUnavailable(side, 'missing_or_invalid_price' if (
            type(value) not in (int, float) or not math.isfinite(value) or value <= 0
        ) else 'missing_or_mismatched_receipt')
    age = (datetime.now(UTC) - stamp.astimezone(UTC)).total_seconds()
    if not math.isfinite(age) or age < 0 or age > max_age_seconds:
        raise FxQuoteSideUnavailable(side, 'stale_or_future')
    return float(value), stamp


async def observe_fx_quote(client, *, account: str, from_currency: str, to_currency: str,
                           inverse: bool = False) -> FxQuoteObservation:
    """Observe one explicit direct or inverse pair in a stable sole Paper session.

    No automatic inverse fallback, shared account-summary rate, delayed data,
    order submission or account-balance completeness is implied.
    """
    source, target = _currency(from_currency), _currency(to_currency)
    if source == target or type(inverse) is not bool:
        raise TradingValidationError('FX quote pair and direction are invalid')
    if (not isinstance(account, str) or not account.startswith('DU') or account != account.strip()
            or (client._settings.ib_paper_account and client._settings.ib_paper_account != account)):
        raise TradingValidationError('FX quote requires the selected Paper account')
    try:
        await asyncio.wait_for(client.ensure_connected(), timeout=client._settings.ib_request_timeout_seconds)
    except TimeoutError:
        raise TradingValidationError('FX quote connection timed out') from None
    generation = client._session_generation
    if not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
        raise TradingValidationError('FX quote requires a valid broker session generation')

    async def check_binding():
        if not client.is_connected() or client.connected_mode != 'paper' or client._session_generation != generation:
            raise TradingValidationError('Paper session changed during FX quote observation')
        try:
            accounts = list(await asyncio.wait_for(client.managed_accounts(),
                                                   timeout=client._settings.ib_request_timeout_seconds))
        except TimeoutError:
            raise TradingValidationError('FX quote account observation timed out') from None
        if (accounts != [account] or not client.is_connected() or client.connected_mode != 'paper'
                or client._session_generation != generation):
            raise TradingValidationError('Paper account or session changed during FX quote observation')

    await check_binding()
    base, quote = (target, source) if inverse else (source, target)
    try:
        qualified = await asyncio.wait_for(
            client.ib.qualifyContractsAsync(Forex(base + quote, exchange='IDEALPRO')),
            timeout=client._settings.ib_request_timeout_seconds)
    except TimeoutError:
        raise TradingValidationError('FX contract qualification timed out') from None
    await check_binding()
    if not isinstance(qualified, (tuple, list)) or len(qualified) != 1 or qualified[0] is None:
        raise TradingValidationError('FX quote requires exactly one qualified contract')
    contract = qualified[0]
    con_id = _validate_contract(contract, base, quote)
    try:
        ticker = await asyncio.wait_for(
            client.request_market_data(contract, market_data_type=1),
            timeout=client._settings.ib_market_data_timeout_seconds + 1.0)
    except TimeoutError:
        raise TradingValidationError('FX quote observation timed out') from None
    await check_binding()
    errors = getattr(client, 'market_data_errors', None)
    if (errors(ticker) if callable(errors)
            else getattr(ticker, '_etrader_market_data_errors', [])):
        raise TradingValidationError('FX quote market data request was rejected')
    if client.ticker_data_mode(ticker) != 'live':
        raise TradingValidationError('A live FX quote feed was not received')
    if _validate_contract(getattr(ticker, 'contract', None), base, quote) != con_id:
        raise TradingValidationError('FX quote market data contract does not match the qualified contract')
    sides = quote_side_diagnostics(client, ticker, client._settings.risk_quote_max_age_seconds)
    for side, category in sides.items():
        if category != 'valid':
            error = FxQuoteSideUnavailable(side, category)
            error.sides = sides
            raise error
    bid, bid_at = _side(client, ticker, 'bid', client._settings.risk_quote_max_age_seconds)
    ask, ask_at = _side(client, ticker, 'ask', client._settings.risk_quote_max_age_seconds)
    if bid > ask:
        raise TradingValidationError('FX quote is crossed')
    rate = 1 / bid if inverse else ask
    if not math.isfinite(rate) or rate <= 0:
        raise TradingValidationError('FX conversion estimate is invalid')
    return FxQuoteObservation(account=account, session_generation=generation, from_currency=source, to_currency=target,
        con_id=con_id, contract_base=base, contract_quote=quote, exchange='IDEALPRO', bid=bid, ask=ask,
        bid_received_at=bid_at, ask_received_at=ask_at, estimated_conversion_rate=rate, inverse=inverse)
