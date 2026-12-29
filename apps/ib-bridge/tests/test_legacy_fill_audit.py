import json
from types import SimpleNamespace

from app.services.legacy_fill_audit import audit_legacy_fills


def test_inventory_does_not_infer_identity_or_status():
    payload = json.dumps({"perm_id": "12", "shares": 2})
    rows = [SimpleNamespace(order_id="1", latest_status="Filled", payload_json=payload),
            SimpleNamespace(order_id="1", latest_status="Filled", payload_json=payload),
            SimpleNamespace(order_id="2", latest_status="UNKNOWN", payload_json='{}'),
            SimpleNamespace(order_id="3", latest_status="Filled", payload_json='invalid')]
    result = audit_legacy_fills(rows, truncated=True)
    assert (result.inspected_count, result.filled_claim_count) == (4, 3)
    assert (result.repeated_payload_count, result.missing_permanent_id_count, result.invalid_payload_count) == (1, 1, 1)
    assert result.truncated and not result.broker_reconciled and not result.authorizes_trading
    assert "12" not in result.model_dump_json()


def test_legacy_missing_inventory_preserves_uncertainty():
    from app.services.legacy_fill_audit import audit_legacy_missing
    rows = [SimpleNamespace(source_event_type="broker_reconcile_missing", latest_status="BrokerMissing"),
            SimpleNamespace(source_event_type="other", latest_status="BrokerMissing"),
            SimpleNamespace(source_event_type="broker_reconcile_missing", latest_status="Filled")]
    result = audit_legacy_missing(rows, truncated=False)
    assert result.inspected_count == 3
    assert result.missing_status_count == result.missing_event_count == 2
    assert result.filled_claim_count == 1
    assert not result.broker_reconciled and not result.authorizes_trading


def test_missing_audit_distinguishes_unscoped_and_invalid_payloads():
    from app.services.legacy_fill_audit import audit_legacy_missing

    def row(payload):
        return SimpleNamespace(order_id="10", source_event_type="broker_reconcile_missing", latest_status="BrokerMissing",
                               payload_json=payload)

    scoped = json.dumps(dict(broker_account="DU1", broker_client_id=0, broker_perm_id=12, broker_contract_id=34))
    result = audit_legacy_missing([row(scoped), row('{}'), row('invalid')], truncated=False)
    assert result.inspected_count == 3
    assert result.missing_scoped_identity_count == result.invalid_payload_count == 1
    assert not result.broker_reconciled

def test_scoped_identity_validation_is_shared_and_does_not_normalize():
    from app.services.scoped_order_identity import scoped_order_identity
    assert scoped_order_identity(10, "DU1", 0, 12, 34) == ("10", "DU1", 0, 12, 34)
    for args in [(None, "DU1", 0, 12, 34), (True, "DU1", 0, 12, 34),
                 ("10", " DU1", 0, 12, 34), ("10", "DU1", False, 12, 34),
                 ("10", "DU1", 0, 0, 34), ("10", "DU1", 0, 12, None)]:
        assert scoped_order_identity(*args) is None


def test_missing_audit_requires_order_id_and_exact_account():
    from app.services.legacy_fill_audit import audit_legacy_missing
    payload = json.dumps(dict(broker_account=" DU1", broker_client_id=0, broker_perm_id=12, broker_contract_id=34))
    row = SimpleNamespace(order_id="10", source_event_type="broker_reconcile_missing",
                          latest_status="BrokerMissing", payload_json=payload)
    assert audit_legacy_missing([row], truncated=False).missing_scoped_identity_count == 1
