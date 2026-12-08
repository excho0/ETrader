"""Exact, reviewable OCA pair scope; never an execution authorization."""
import hashlib
import hmac
import json

from app.models.trading import OcaPairApprovalScope


def fingerprint(scope: OcaPairApprovalScope) -> str:
    payload = scope.model_dump(mode='json', exclude={'fingerprint', 'notice', 'authorizes_execution'})
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def validated_scope(raw: object) -> OcaPairApprovalScope:
    scope = OcaPairApprovalScope.model_validate(raw)
    if (not scope.account.startswith('DU') or scope.preview_observed_at.tzinfo is None or scope.preview_observed_at.utcoffset() is None
            or scope.client_request_id != scope.client_request_id.strip()
            or scope.notice != OcaPairApprovalScope.model_fields['notice'].default
            or not hmac.compare_digest(scope.fingerprint, fingerprint(scope))
            or scope.take_profit_price <= scope.stop_loss_price):
        raise ValueError('Invalid OCA approval scope')
    return scope
