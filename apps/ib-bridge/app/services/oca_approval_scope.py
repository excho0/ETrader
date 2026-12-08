"""Exact, reviewable OCA pair scope; never an execution authorization."""
import hashlib
import hmac
import json

from app.models.trading import OcaPairApprovalScope, PositionExitOcaRequest
from app.services.submission_journal import _identity


def fingerprint(scope: OcaPairApprovalScope) -> str:
    excluded = {'fingerprint', 'notice', 'authorizes_execution'}
    # Preserve verification of scopes created before the complete-order hash.
    if scope.scope_version == 1:
        excluded |= {'scope_version', 'order_fingerprint', 'requester', 'request_source', 'agent_id', 'run_id', 'strategy_id'}
    payload = scope.model_dump(mode='json', exclude=excluded)
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def validated_scope(raw: object) -> OcaPairApprovalScope:
    scope = OcaPairApprovalScope.model_validate(raw)
    if (not scope.account.startswith('DU') or scope.preview_observed_at.tzinfo is None or scope.preview_observed_at.utcoffset() is None
            or scope.client_request_id != scope.client_request_id.strip()
            or (scope.scope_version == 1 and (scope.order_fingerprint is not None or any(
                value is not None for value in (scope.requester, scope.request_source, scope.agent_id, scope.run_id, scope.strategy_id))))
            or (scope.scope_version == 2 and scope.order_fingerprint is None)
            or scope.notice != OcaPairApprovalScope.model_fields['notice'].default
            or not hmac.compare_digest(scope.fingerprint, fingerprint(scope))
            or scope.take_profit_price <= scope.stop_loss_price):
        raise ValueError('Invalid OCA approval scope')
    if scope.scope_version == 2:
        order = PositionExitOcaRequest(instrument_type=scope.instrument_type, symbol=scope.symbol,
            quantity=scope.quantity, take_profit_price=scope.take_profit_price, stop_loss_price=scope.stop_loss_price,
            exchange=scope.exchange, currency=scope.currency, primary_exchange=scope.primary_exchange,
            time_in_force=scope.time_in_force, client_request_id=scope.client_request_id,
            requester=scope.requester, request_source=scope.request_source, agent_id=scope.agent_id,
            run_id=scope.run_id, strategy_id=scope.strategy_id)
        _, complete_order_fingerprint = _identity('oca', order)
        if not hmac.compare_digest(scope.order_fingerprint, complete_order_fingerprint):
            raise ValueError('OCA approval scope and order fingerprint differ')
    return scope
