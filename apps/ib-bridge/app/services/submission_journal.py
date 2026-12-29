"""Durable broker submission journal; unresolved attempts deliberately fail closed."""
from __future__ import annotations

import hashlib
import json

from pydantic import BaseModel

from app.core.errors import TradingValidationError
from app.db import IdempotencyRecord, SubmissionIntent, database
from app.models.trading import (OcaLegJournalObservation, OrderSubmissionResponse, UnresolvedSubmissionIntent,
                                UnresolvedSubmissionIntentsResponse)


def _identity(operation: str, request: BaseModel) -> tuple[str, str]:
    request_id = getattr(request, "client_request_id", None)
    if not request_id or not isinstance(request_id, str) or not request_id.strip() or request_id != request_id.strip():
        raise TradingValidationError("client_request_id is required for broker order submissions")
    payload = {"operation": operation, "request": request.model_dump(mode="json")}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return request_id, hashlib.sha256(encoded).hexdigest()


def broker_reference(operation: str, request: BaseModel) -> str | None:
    request_id, _ = _identity(operation, request)
    if operation == "replace":
        # Changing the original order's reference during modification could erase
        # its identity or be rejected by IBKR. Correlate via its existing order ID.
        return None
    digest = hashlib.sha256(("etrader-v1\0" + operation + "\0" + request_id).encode()).hexdigest()
    return "ET" + digest[:24]


def _replay_or_check(request_id: str, fingerprint: str, account: str, operation: str) -> OrderSubmissionResponse | None:
    prior = SubmissionIntent.get_or_none(SubmissionIntent.request_id == request_id)
    if prior is not None:
        if prior.operation != operation:
            raise TradingValidationError("Recorded request belongs to a different operation")
        if prior.account != account:
            raise TradingValidationError("The recorded request belongs to a different broker account")
        if prior.fingerprint != fingerprint:
            raise TradingValidationError("client_request_id was already used for a different request")
        if prior.state == "not_sent":
            raise TradingValidationError("This request was rejected before submission; use a new client_request_id")
        if prior.state != "completed" or not prior.response_json:
            raise TradingValidationError("A broker submission outcome is unresolved; reconcile broker state before retrying")
        try:
            response = OrderSubmissionResponse.model_validate_json(prior.response_json)
        except ValueError:
            raise TradingValidationError("Stored submission response is invalid; reconcile broker state") from None
        if (response.broker_account != account or response.client_request_id != request_id
                or prior.operation != operation):
            raise TradingValidationError("Stored submission response identity is unverified; reconcile broker state")
        return response.model_copy(update={"idempotent_replay": True})
    if IdempotencyRecord.get_or_none(IdempotencyRecord.client_request_id == request_id):
        raise TradingValidationError("Legacy request ID has no verifiable request fingerprint; use broker reconciliation")
    if SubmissionIntent.select().where(SubmissionIntent.state.not_in(("completed", "not_sent"))).exists():
        raise TradingValidationError("A broker submission outcome is unresolved; reconcile broker state before another submission")
    return None


def replay(operation: str, request: BaseModel, *, account: str) -> OrderSubmissionResponse | None:
    request_id, fingerprint = _identity(operation, request)
    if not account:
        raise TradingValidationError("Verified broker account is required for replay")
    # A read error must propagate and prevent order creation.
    return _replay_or_check(request_id, fingerprint, account, operation)


def begin(operation: str, request: BaseModel, *, account: str) -> OrderSubmissionResponse | None:
    request_id, fingerprint = _identity(operation, request)
    if not account:
        raise TradingValidationError("Verified broker account is required before submission")
    # A second process cannot insert a competing intent while this transaction runs.
    with database.atomic("IMMEDIATE"):
        result = _replay_or_check(request_id, fingerprint, account, operation)
        if result is not None:
            return result
        SubmissionIntent.create(request_id=request_id, fingerprint=fingerprint, operation=operation,
                                account=account, request_json=request.model_dump_json(), state="pending",
                                broker_reference=broker_reference(operation, request))
    return None


def complete(operation: str, request: BaseModel, response: OrderSubmissionResponse) -> None:
    request_id, fingerprint = _identity(operation, request)
    with database.atomic("IMMEDIATE"):
        intent = SubmissionIntent.get_or_none(SubmissionIntent.request_id == request_id)
        if (intent is None or intent.fingerprint != fingerprint or intent.operation != operation
                or intent.state != "pending" or not intent.account
                or response.broker_account != intent.account or response.client_request_id != request_id):
            raise TradingValidationError("Submission response does not match the pending account and request")
        count = (SubmissionIntent.update(state="completed", response_json=response.model_dump_json())
                 .where((SubmissionIntent.request_id == request_id) & (SubmissionIntent.fingerprint == fingerprint)
                        & (SubmissionIntent.operation == operation) & (SubmissionIntent.account == intent.account)
                        & (SubmissionIntent.state == "pending")).execute())
        if count != 1:
            raise TradingValidationError("Submission journal changed unexpectedly; broker reconciliation required")



def record_pre_send_rejection(operation: str, request: BaseModel, *, account: str, reason: str) -> None:
    """Called only after a synchronous guard proves no broker call was entered."""
    if reason not in {"quote_rejected_before_send", "account_observation_rejected_before_send",
                      "fx_observation_rejected_before_send", "pending_fx_observation_rejected_before_send",
                      "oca_pair_rejected_before_send"}:
        raise TradingValidationError("Invalid pre-send rejection reason")
    request_id, fingerprint = _identity(operation, request)
    with database.atomic("IMMEDIATE"):
        count = (SubmissionIntent.update(state="not_sent", response_json=json.dumps({"reason": reason}))
                 .where((SubmissionIntent.request_id == request_id) & (SubmissionIntent.fingerprint == fingerprint)
                        & (SubmissionIntent.operation == operation) & (SubmissionIntent.account == account)
                        & (SubmissionIntent.state == "pending")).execute())
        if count != 1:
            raise TradingValidationError("Submission journal changed unexpectedly; broker reconciliation required")


def unresolved() -> UnresolvedSubmissionIntentsResponse:
    # Keep the parent intents and their local leg markers in one SQLite snapshot.
    with database.atomic():
        rows = list(SubmissionIntent.select().where(SubmissionIntent.state.not_in(("completed", "not_sent")))
                    .order_by(SubmissionIntent.created_at).limit(100))
        intents = []
        for row in rows:
            legs = None
            if row.operation == "oca":
                leg_rows = database.execute_sql(
                    "SELECT leg_index, broker_reference, state, updated_at FROM oca_leg_journal "
                    "WHERE request_id = ? ORDER BY leg_index", (row.request_id,)).fetchall()
                legs = [OcaLegJournalObservation(leg_index=leg, broker_reference=reference,
                                                state=state, updated_at=updated_at)
                        for leg, reference, state, updated_at in leg_rows]
            intents.append(UnresolvedSubmissionIntent(
                request_id=row.request_id, operation=row.operation, account=row.account,
                created_at=row.created_at.isoformat(), request=json.loads(row.request_json),
                broker_reference=row.broker_reference, oca_legs=legs))
        return UnresolvedSubmissionIntentsResponse(intents=intents)


def pending_intent(request_id: str) -> SubmissionIntent:
    row = SubmissionIntent.get_or_none((SubmissionIntent.request_id == request_id) & (SubmissionIntent.state == "pending"))
    if row is None:
        raise TradingValidationError("No unresolved submission with this request ID")
    return row
