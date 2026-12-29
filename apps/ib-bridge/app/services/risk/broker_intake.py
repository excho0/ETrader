"""Partial broker-observation intake; never a reconciliation or order gate."""
import json
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext

from app.models.trading import BrokerExecutionSnapshot
from app.services.risk.daily_ledger import DailyExposureLedger, ExposureFill, LedgerError


def _bounded_positive(value: str) -> Decimal:
    if (not isinstance(value, str) or len(value) > 64
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", value, flags=re.ASCII)):
        raise LedgerError("Execution quantity or price is invalid")
    try:
        result = Decimal(value)
        if not result.is_finite() or result <= 0 or len(result.as_tuple().digits) > 32 or abs(result.adjusted()) > 18:
            raise LedgerError("Execution quantity or price is outside the supported range")
        return result
    except (InvalidOperation, ValueError) as exc:
        raise LedgerError("Execution quantity or price is invalid") from exc


def _prepare_stock_observations(ledger: DailyExposureLedger, snapshot: BrokerExecutionSnapshot, *, account: str) -> list[ExposureFill]:
    """Prepare supported observations without claiming complete broker history.

    Caller supplies a snapshot produced by the broker client; this function does
    not verify its origin, broker coverage, account base currency, or commissions.
    The configured ledger currency must have been independently verified.
    """
    if not account or snapshot.account != account:
        raise LedgerError("Execution snapshot account does not match ledger account")
    if snapshot.observed_at.tzinfo is None or snapshot.observed_at.utcoffset() is None:
        raise LedgerError("Execution snapshot timestamp must include a timezone")
    if (len(snapshot.executions) > 2000 or snapshot.truncated or snapshot.observed_count_is_lower_bound
            or snapshot.observed_count != len(snapshot.executions)):
        raise LedgerError("A truncated or inconsistent snapshot cannot be ingested")
    ledger_state = ledger.snapshot(account, datetime.now(UTC))
    base_currency = ledger_state['currency']
    if snapshot.broker_mode not in ('paper', 'live') or snapshot.broker_mode != ledger_state['broker_mode']:
        raise LedgerError("Execution snapshot broker mode does not match ledger mode")
    prepared = []
    seen_execution_ids: set[str] = set()
    for execution in snapshot.executions:
        if execution.account != account or execution.model_code != "":
            raise LedgerError("Execution account or model does not match ledger scope")
        if execution.execution_id in seen_execution_ids:
            raise LedgerError("Duplicate execution IDs make the snapshot ambiguous")
        seen_execution_ids.add(execution.execution_id)
        if (execution.security_type != 'STK' or not execution.contract_id or execution.contract_id <= 0
                or execution.currency != base_currency or execution.multiplier not in ('', '1')):
            raise LedgerError("Unsupported product, contract or execution currency")
        if (execution.combo_legs or execution.combo_legs_truncated
                or execution.combo_legs_observed_count not in (None, 0)
                or execution.delta_neutral is not None or execution.expiry or execution.right
                or execution.strike is not None):
            raise LedgerError("Stock execution contains unsupported contract terms")
        if execution.pending_price_revision is not False:
            raise LedgerError("Execution price revision state is pending or unavailable")
        if execution.side not in ('BOT', 'SLD', 'BUY', 'SELL'):
            raise LedgerError("Execution side is unavailable")
        quantity, price = _bounded_positive(execution.quantity), _bounded_positive(execution.price)
        try:
            timestamp = datetime.fromisoformat(execution.executed_at or '')
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise ValueError("timezone required")
            execution_utc = timestamp.astimezone(UTC)
            observation_utc = snapshot.observed_at.astimezone(UTC)
        except (ValueError, TypeError, OverflowError) as exc:
            raise LedgerError("Execution timestamp must include a timezone") from exc
        if execution_utc > observation_utc:
            raise LedgerError("Execution timestamp is later than its observation")
        # Round upwards to whole millionths so conversion never understates the
        # supplied stock notional. Do not infer fees, FX, future corrections or
        # whether the broker supplied all executions.
        with localcontext() as context:
            context.prec = 100
            micros = int((quantity * price * 1_000_000).to_integral_value(rounding=ROUND_CEILING))
        if micros <= 0 or micros > 2**63 - 1:
            raise LedgerError("Execution notional exceeds supported range")
        amount = f"{micros // 1_000_000}.{micros % 1_000_000:06d}"
        # Exact source evidence is stored with the amount. It is not proof of
        # origin or coverage; differing source fields require reconciliation.
        evidence = {"version": 2, "account": account, "execution_id": execution.execution_id,
                    "contract_id": execution.contract_id, "security_type": execution.security_type,
                    "symbol": execution.symbol, "local_symbol": execution.local_symbol,
                    "trading_class": execution.trading_class, "currency": execution.currency,
                    "contract_exchange": execution.contract_exchange,
                    "execution_exchange": execution.execution_exchange,
                    "multiplier": execution.multiplier, "side": execution.side,
                    "quantity": execution.quantity, "price": execution.price,
                    "executed_at": execution.executed_at, "pending_price_revision": execution.pending_price_revision,
                    "client_id": execution.client_id, "order_id": execution.order_id,
                    "permanent_id": execution.permanent_id, "order_reference": execution.order_reference,
                    "model_code": execution.model_code}
        serialized = json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False)
        prepared.append(ExposureFill(execution.execution_id, None, amount, timestamp, serialized))
    return prepared


def ingest_stock_observations(ledger: DailyExposureLedger, snapshot: BrokerExecutionSnapshot, *, account: str) -> int:
    prepared = _prepare_stock_observations(ledger, snapshot, account=account)
    ledger.record_fills(account, prepared)
    return len(prepared)


def compare_stock_observations(ledger: DailyExposureLedger, snapshot: BrokerExecutionSnapshot, *, account: str,
                               request_ids: dict[str, str] | None = None):
    """Compare evidence only; an absent record is not proof of broker state."""
    prepared = _prepare_stock_observations(ledger, snapshot, account=account)
    # The caller supplies only independently checked durable intent matches.
    # This path is read-only and never changes stored attribution.
    if request_ids:
        from dataclasses import replace
        observed_ids = {fill.execution_id for fill in prepared}
        if not set(request_ids).issubset(observed_ids):
            raise LedgerError("Attribution contains an unobserved execution")
        prepared = [replace(fill, request_id=request_ids.get(fill.execution_id)) for fill in prepared]
    result = ledger.compare_observed_fills(account, prepared)
    result["broker_observed_at"] = snapshot.observed_at.isoformat()
    return result
