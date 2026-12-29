"""Require an atomically prepared Paper OCA intent at every send boundary."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal

from app.core.errors import TradingValidationError

@dataclass(frozen=True)
class PreparedPair:
    reference: str
    account: str
    binding: tuple[int, str]
    contract_id: int
    security_type: str
    quantity: float
    take_profit: float
    stop_loss: float
    tif: str


_prepared: ContextVar[PreparedPair | None] = ContextVar("prepared_oca", default=None)


@contextmanager
def prepared_oca_submission(request, *, account: str, binding: tuple[int, str], contract_id: int):
    """Authorize only the exact durable OCA intent prepared by TradingService."""
    from app.services import execution_guard, submission_journal

    if (not isinstance(binding, tuple) or len(binding) != 2
            or type(binding[0]) is not int or binding[0] <= 0
            or type(binding[1]) is not str or not binding[1]
            or type(account) is not str or not account):
        raise TradingValidationError("A valid Paper account and broker session binding are required")
    execution_guard.assert_owned()
    request_id, fingerprint = submission_journal._identity("oca", request)
    intent = submission_journal.pending_intent(request_id)
    reference = submission_journal.broker_reference("oca", request)
    if (not account or intent.operation != "oca" or intent.account != account
            or intent.fingerprint != fingerprint or intent.broker_reference != reference
            or binding[1] != account):
        raise TradingValidationError("A matching prepared Paper OCA intent is required")
    rows = submission_journal.database.execute_sql(
        "SELECT leg_index, broker_reference, state FROM oca_leg_journal WHERE request_id = ? ORDER BY leg_index",
        (request_id,),
    ).fetchall()
    if (len(rows) != 2 or [row[0] for row in rows] != [0, 1]
            or any(row[1] != f"{reference}-{row[0]}" for row in rows)
            or any(row[2] not in {"planned", "attempted"} for row in rows)):
        raise TradingValidationError("Prepared OCA leg journal is incomplete")
    if type(contract_id) is not int or not 0 < contract_id < 2147483647:
        raise TradingValidationError("A verified OCA contract identity is required")
    token = _prepared.set(PreparedPair(reference, account, binding, contract_id,
                                       {"stock": "STK", "forex": "CASH"}[request.instrument_type], request.quantity,
                                       request.take_profit_price, request.stop_loss_price, request.time_in_force))
    try:
        yield
    finally:
        _prepared.reset(token)


def require_verified_oca_controls(order_reference: str | None = None,
                                  binding: tuple[int, str] | None = None) -> None:
    """Fail closed outside the service's exact prepared Paper pair context."""
    from app.services import execution_guard

    state = _prepared.get()
    if state is None or order_reference is None or binding is None:
        raise TradingValidationError(
            "OCA submission is blocked without a matching, risk-checked Paper pair approval and durable intent"
        )
    reference, account, expected_binding = state.reference, state.account, state.binding
    if (binding != expected_binding or binding[1] != account
            or order_reference not in {reference, f"{reference}-0", f"{reference}-1"}):
        raise TradingValidationError("OCA send does not match its prepared pair intent")
    execution_guard.assert_owned()


def require_oca_leg_terms(contract, order, binding: tuple[int, str]) -> None:
    """Validate actual broker objects immediately before a possible send."""
    reference = getattr(order, "orderRef", None)
    require_verified_oca_controls(reference, binding)
    state = _prepared.get()
    if state is None or reference not in {f"{state.reference}-0", f"{state.reference}-1"}:
        raise TradingValidationError("An exact OCA leg reference is required")
    first = reference.endswith("-0")
    expected_type = "LMT" if first else "STP"
    price = getattr(order, "lmtPrice" if first else "auxPrice", None)
    expected_price = state.take_profit if first else state.stop_loss
    def matches_number(value, expected):
        return (type(value) in (int, float, Decimal) and Decimal(str(value)).is_finite()
                and Decimal(str(value)) == Decimal(str(expected)))
    if (type(getattr(contract, "conId", None)) is not int or contract.conId != state.contract_id
            or getattr(contract, "secType", None) != state.security_type
            or getattr(order, "action", None) != "SELL"
            or getattr(order, "orderType", None) != expected_type
            or not matches_number(getattr(order, "totalQuantity", None), state.quantity)
            or not matches_number(price, expected_price)
            or getattr(order, "tif", None) != state.tif
            or getattr(order, "ocaGroup", "") != f"etrader-exit-{state.reference}" or getattr(order, "ocaType", None) != 1
            or getattr(order, "account", "") not in ("", state.account)
            or getattr(order, "transmit", None) is not True
            or getattr(order, "parentId", None) != 0
            or getattr(order, "outsideRth", None) is not False
            or getattr(order, "allOrNone", None) is not False
            or getattr(order, "goodAfterTime", None) != ""
            or getattr(order, "goodTillDate", None) != ""
            or getattr(order, "hedgeType", None) != ""):
        raise TradingValidationError("OCA broker leg differs from the prepared pair")


def is_prepared_oca() -> bool:
    return _prepared.get() is not None
