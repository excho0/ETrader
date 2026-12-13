"""Require an atomically prepared Paper OCA intent at every send boundary."""
from contextlib import contextmanager
from contextvars import ContextVar

from app.core.errors import TradingValidationError

_prepared: ContextVar[tuple[str, str, tuple[int, str]] | None] = ContextVar("prepared_oca", default=None)


@contextmanager
def prepared_oca_submission(request, *, account: str, binding: tuple[int, str]):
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
    token = _prepared.set((reference, account, binding))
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
    reference, account, expected_binding = state
    if (binding != expected_binding or binding[1] != account
            or order_reference not in {reference, f"{reference}-0", f"{reference}-1"}):
        raise TradingValidationError("OCA send does not match its prepared pair intent")
    execution_guard.assert_owned()
