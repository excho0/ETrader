"""Internal OCA send-boundary journal primitives.

An attempted leg may or may not have reached the broker. Neither state is
broker acknowledgement or evidence of fills. Account-value and FX gates still
block OCA submission until their independent verification is complete.
"""
from datetime import UTC, datetime
from uuid import uuid4

from app.core.errors import TradingValidationError
from app.db import AuditEventRecord, SubmissionIntent, database, dump_json
from app.models.trading import PositionExitOcaRequest
from app.services import execution_guard, submission_journal


def _intent(request: PositionExitOcaRequest, account: str):
    request_id, fingerprint = submission_journal._identity('oca', request)
    intent = submission_journal.pending_intent(request_id)
    reference = submission_journal.broker_reference('oca', request)
    if (not account or intent.account != account or intent.operation != 'oca'
            or intent.fingerprint != fingerprint or intent.broker_reference != reference):
        raise TradingValidationError('OCA leg identity does not match the pending intent')
    return request_id, reference


def initialize(request: PositionExitOcaRequest, *, account: str) -> None:
    """Create both planned legs inside the caller's atomic preparation transaction."""
    execution_guard.assert_owned()
    if not database.in_transaction():
        raise TradingValidationError('OCA leg initialization requires an enclosing transaction')
    request_id, reference = _intent(request, account)
    for leg in (0, 1):
        database.execute_sql('INSERT INTO oca_leg_journal VALUES (?, ?, ?, ?, ?)',
                             (request_id, leg, f'{reference}-{leg}', 'planned', datetime.now(UTC).isoformat()))
    execution_guard.assert_owned()


def no_attempts(request: PositionExitOcaRequest, *, account: str) -> bool:
    """Prove that both durable legs remain planned and no order call was entered."""
    request_id, reference = _intent(request, account)
    rows = database.execute_sql(
        'SELECT leg_index, broker_reference, state FROM oca_leg_journal WHERE request_id = ? ORDER BY leg_index',
        (request_id,)).fetchall()
    return (len(rows) == 2 and [row[0] for row in rows] == [0, 1]
            and all(row[1] == f'{reference}-{row[0]}' and row[2] == 'planned' for row in rows))


def mark_attempted(request: PositionExitOcaRequest, *, account: str, leg: int) -> None:
    """Persist possible effect before a send; a retry is deliberately rejected."""
    if type(leg) is not int or leg not in (0, 1):
        raise TradingValidationError('Invalid OCA leg index')
    execution_guard.assert_owned()
    with database.atomic('IMMEDIATE'):
        request_id, reference = _intent(request, account)
        rows = database.execute_sql(
            'SELECT leg_index, broker_reference, state FROM oca_leg_journal WHERE request_id = ? ORDER BY leg_index',
            (request_id,)).fetchall()
        if (len(rows) != 2 or [r[0] for r in rows] != [0, 1]
                or any(r[1] != f'{reference}-{r[0]}' for r in rows)
                or rows[leg][2] != 'planned' or (leg == 1 and rows[0][2] != 'attempted')):
            raise TradingValidationError('OCA leg state is invalid or already attempted; reconcile before retry')
        # The guard and leg marker commit together, before any future broker call.
        execution_guard.mark_effect_possible()
        cursor = database.execute_sql(
            "UPDATE oca_leg_journal SET state = 'attempted', updated_at = ? "
            "WHERE request_id = ? AND leg_index = ? AND state = 'planned'",
            (datetime.now(UTC).isoformat(), request_id, leg))
        if cursor.rowcount != 1:
            raise TradingValidationError('OCA leg state changed')
        AuditEventRecord.insert(event_id=str(uuid4()), event_type='oca_leg_send_attempted',
            created_at=datetime.now(UTC), client_request_id=request_id, status='outcome_unknown',
            payload_json=dump_json({'leg_index': leg, 'broker_reference': f'{reference}-{leg}'})).execute()
        execution_guard.assert_owned()


def mark_attempted_reference(order_reference: str, *, account: str) -> None:
    """Persist possible OCA effect from the exact broker order reference."""
    if type(order_reference) is not str or not order_reference:
        raise TradingValidationError('Invalid OCA order reference')
    reference, separator, raw_leg = order_reference.rpartition('-')
    if not separator or raw_leg not in {'0', '1'}:
        raise TradingValidationError('Invalid OCA order reference')
    leg = int(raw_leg)
    execution_guard.assert_owned()
    with database.atomic('IMMEDIATE'):
        intent = SubmissionIntent.get_or_none(SubmissionIntent.broker_reference == reference)
        if (intent is None or intent.operation != 'oca' or intent.account != account
                or intent.state != 'pending' or not account):
            raise TradingValidationError('OCA leg reference has no matching pending intent')
        rows = database.execute_sql(
            'SELECT leg_index, broker_reference, state FROM oca_leg_journal WHERE request_id = ? ORDER BY leg_index',
            (intent.request_id,)).fetchall()
        if (len(rows) != 2 or [row[0] for row in rows] != [0, 1]
                or any(row[1] != f'{reference}-{row[0]}' for row in rows)
                or rows[leg][2] != 'planned' or (leg == 1 and rows[0][2] != 'attempted')):
            raise TradingValidationError('OCA leg state is invalid or already attempted; reconcile before retry')
        execution_guard.mark_effect_possible()
        cursor = database.execute_sql(
            "UPDATE oca_leg_journal SET state = 'attempted', updated_at = ? "
            "WHERE request_id = ? AND leg_index = ? AND state = 'planned'",
            (datetime.now(UTC).isoformat(), intent.request_id, leg))
        if cursor.rowcount != 1:
            raise TradingValidationError('OCA leg state changed')
        AuditEventRecord.insert(event_id=str(uuid4()), event_type='oca_leg_send_attempted',
            created_at=datetime.now(UTC), client_request_id=intent.request_id, status='outcome_unknown',
            payload_json=dump_json({'leg_index': leg, 'broker_reference': order_reference})).execute()
        execution_guard.assert_owned()
