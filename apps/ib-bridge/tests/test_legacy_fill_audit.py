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
